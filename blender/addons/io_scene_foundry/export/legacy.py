"""JMS/ASS backend for Foundry's prepared VirtualScene.

The normal export path owns evaluation, filtering, triangulation, face overrides,
animation sampling and restoration. This adapter only converts that result into
the reusable legacy format models and writes files below the data asset folder.
"""
from ..exceptions import ExportCancelled
from ..constants import VALID_MESHES
from ..coordinate_system import geometry_matrix
from ..lightmap_regions import lightmap_region_triangles
from ..game.patches import ToolPatcher
from collections import defaultdict
from contextlib import nullcontext
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from getpass import getuser
from math import degrees
from pathlib import Path
from tempfile import NamedTemporaryFile
import io
import json
import os
import re
import subprocess
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import bpy
from mathutils import Matrix, Quaternion, Vector

from .process import ExportScene
from .export_info import FaceSides
from .cinematic import CinematicScene, set_actor_animation_compression
from .legacy_materials import material_variant
from .halo2_water import water_plane_height
from .halo2_instances import collect_lightprobe_settings, write_lightprobe_flags
from .cleanup import ANIMATION_EXTENSIONS, prune_intermediates, prune_animation_variants
from .shader_collections import (HALO1_BSP_FLAGS, ShaderCollections, halo1_shader_lookup,
                                 is_halo1_bsp_special_material)
from .sky_lights import ClassicSkyLights
from .particle_model import particle_model_template
from .halo2_decorators import (DecoratorUpdate, child_name as decorator_child_name,
                               shader_path as decorator_shader_path,
                               manifest_path as decorator_manifest_path,
                               is_quad_only as is_quad_only_decorator,
                               DEFAULT_SHADER as H2_DECORATOR_DEFAULT_SHADER,
                               ensure_default_shader as ensure_halo2_decorator_shader)
from .halo3_shader_paths import (Halo3ShaderPaths,
                                manifest_path as halo3_shader_manifest_path,
                                shader_import_paths as halo3_shader_import_paths,
                                repair_shader_references as repair_halo3_shader_references)
from ..halo1_animation_names import slot_name_warning as halo1_slot_name_warning
from ..legacy import jms_format as jms
from ..legacy import ass_format as ass
from ..legacy.seam_geometry import ass_seam_triangles
from ..legacy.mirror import mirror_ass, mirror_jms, mirror_transform
from ..legacy.mesh_geometry import clean_ass_mesh
from ..legacy.import_info import FRAME_PREFIXES
from ..legacy.lighting import jms_emissive_unsupported
from ..legacy.references import ASS_GAMES, ass_game_object_extensions, ass_reference_name, ass_reference_prefix
from ..legacy.writers import VERSIONS, TextWriter, hierarchy, legacy_bone_order, node_checksum, write_jms, write_ass
from ..legacy.halo1_graph_repair import repair_animation_graph
from ..legacy.halo1_skeleton import Halo1Skeleton, node_records, preserve_animation_graph, validate_animation_skeleton
from ..legacy.halo2_lods import prepare_sources as prepare_halo2_render, validate_sources as validate_halo2_render
from ..legacy.halo2_animation import skeleton_output as animation_skeleton, validate_existing_sources as validate_animation_sources
from ..legacy.halo2_jmi import validate_sources as validate_halo2_jmi, validate_output as validate_halo2_jmi_output
from ..legacy.halo3_particle import validate_output as validate_halo3_particle_output
from ..tags.backend import TagDocument
from ..tags.halo2_water import water_settings, write_water_definition
from ..tags.sky import SkyDocument, SkyLightRecord, MAX_SKY_LIGHTS
from ..tags.halo1_emissive import (HALO1_EMISSIVE_SHADER_EXTENSIONS, asset_shader_folder, localize_shader_environment,
                                 shader_environment_path,
                                 write_material_emissive)
from ..tags.halo1_shader_paths import (INVALID_SHADER_PATH, LEGACY_INVALID_SHADER_PATH, ensure_invalid_shader,
                                      shader_import_paths, repair_shader_references)
from ..tags.halo1_shader_conversion import convert_shader
from ..tags.animation_graph import AnimationGraphTag
from ..tags.animation_names import compiled_animation_name_key
from ..tags.render_model import RenderModelMetadataTag
from ..tags.model_blender import ModelTag
from ..tags.object import ObjectDocument
from ..tags.scenario import ScenarioDocument
from ..tags.seams import StructureSeamsDocument
from ..tags.structure_design import StructureDesignDocument
from ..tools.scenario.lightmap import run_halo1_lightmapper, run_lightmapper
from .. import utils, foundry_output


def legacy_instance_name(name: str, props: dict, mesh_type: int,
                         target_game: str | None = None) -> str:
    """Encode pre-Reach instanced-geometry policies in the ASS instance name."""
    if target_game in {'halo3', 'halo3odst'} and mesh_type == 18:
        # Tool identifies design-water geometry by its instance prefix.
        return '~' + name.lstrip('~')
    prefix = {4: '%', 5: '@', 6: '$', 11: '%'}.get(mesh_type, '')
    base_name = name.lstrip('%@$')
    if mesh_type != 4:
        if not prefix and (base_name.split(':', 1)[0].casefold() == 'frame'
                           or base_name.casefold().startswith(FRAME_PREFIXES)):
            # Imported export frames can also carry geometry. After flattening,
            # their mesh is a sibling of the other surfaces, not their parent.
            # Tool must not select that mesh as a new export hierarchy root.
            base_name = 'mesh ' + base_name
        return prefix + base_name

    # Imported names already contain the source policy symbols. Rebuild them
    # from the current properties once, so editing a policy can clear it too.
    base_name = base_name.lstrip('+-!?*>&^<|')

    if target_game in {'halo3', 'halo3odst'}:
        from ..legacy.instance_fade import instance_pixel_fade_name
        base_name = instance_pixel_fade_name(
            base_name, props.get('bungie_mesh_poop_fade_pixels_start', 0),
            props.get('bungie_mesh_poop_fade_pixels_end', 0))

    pathfinding = {0: '-', 2: '+'}.get(props.get('bungie_mesh_poop_pathfinding'), '')
    lighting = {1: '>', 2: '!', 3: '?'}.get(props.get('bungie_mesh_poop_lighting'), '')
    flags = ''.join((
        '*' if props.get('bungie_mesh_poop_is_render_only') else '',
        '&' if props.get('bungie_mesh_poop_chops_portals') else '',
        '^' if props.get('bungie_mesh_poop_does_not_block_aoe') else '',
        '<' if target_game != 'halo2' and props.get('bungie_mesh_poop_excluded_from_lightprobes') else '',
        '|' if props.get('bungie_mesh_poop_decal_spacing') else '',
    ))
    return '%' + pathfinding + lighting + flags + base_name


def filename(name):
    if not name or name in {'.', '..'} or any(c in name for c in '<>:"/\\|?*\r\n') or name.endswith((' ', '.')):
        raise ExportCancelled(f'Invalid legacy export filename: {name!r}')
    return name


def jmi_text(version: int, children: list[str]) -> str:
    """Serialize the manifest consumed by legacy bulk asset importers."""
    if version < 8207:
        raise ExportCancelled(f'JMI is unavailable for JMS version {version}')
    if not children:
        raise ExportCancelled('JMI requires at least one child model')
    return '\n'.join((str(version), str(len(children)), *children, ''))


def transform(matrix, scale=1, inverse_rotation=False):
    rotation = matrix.to_quaternion()
    if inverse_rotation:
        rotation.invert()
    return jms.Transform((rotation.x, rotation.y, rotation.z, rotation.w), tuple(c * scale for c in matrix.translation))


def write_outputs(outputs, *, maya_order=False, auxiliary_outputs=(), source_root=None):
    """Stage the whole batch and list the source files as they are written."""
    outputs = list(outputs)
    source_count = len(outputs)
    outputs.extend(auxiliary_outputs)
    staged = []
    try:
        for path, asset in outputs:
            foundry_output._raise_if_cancel_requested()
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', dir=path.parent,
                                    prefix=path.name + '.', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                staged.append((temporary, path))
                if isinstance(asset, jms.JMS):
                    write_jms(asset, stream, maya_order=maya_order)
                elif isinstance(asset, ass.ASS):
                    # Match the Max ASS writer's fixed decimal precision.
                    # Significant-digit formatting truncates large BSP
                    # translations and changes portal-plane arithmetic.
                    write_ass(asset, stream, decimal_places=10)
                else:
                    stream.write(asset)
        # Honour a request received during the final serialization or
        # before replacing any existing intermediate files.
        foundry_output._raise_if_cancel_requested()
        if source_count:
            print("\n\nExporting Source Files")
            print("-----------------------------------------------------------------------\n")
        for index, (temporary, path) in enumerate(staged):
            temporary.replace(path)
            if index < source_count:
                name = path.relative_to(source_root) if source_root is not None else path.name
                print(f'--- {name}')
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def ensure_asset_marker(asset_path: Path, data_dir: Path, scene_settings) -> Path:
    """Create the small sidecar used to identify an H1-ODST asset folder."""
    marker = asset_path / f'{asset_path.name}.sidecar.xml'
    scene_settings.sidecar_path = str(marker.relative_to(data_dir))
    if marker.is_file():
        return marker

    metadata = ET.Element('Metadata')
    header = ET.SubElement(metadata, 'Header')
    values = {
        'MainRev': '0',
        'PointRev': '6',
        'Description': 'Forged in Foundry',
        'Created': datetime.today().strftime('%Y-%m-%d %H:%M:%S'),
        'By': getuser(),
        'DirectoryType': 'TAE.Shared.NWOAssetDirectory',
        'Schema': '1',
        'SourceBlend': utils.relative_path(bpy.data.filepath) if bpy.data.filepath else '',
        'BlenderVersion': bpy.app.version_string,
        'FoundryVersion': utils.get_version_string(),
        'AnimationOnly': str(scene_settings.asset_type == 'animation'),
    }
    for name, value in values.items():
        ET.SubElement(header, name).text = value
    ET.SubElement(metadata, 'FaceCollections')

    marker.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode='wb', dir=marker.parent,
                            prefix=marker.name + '.', suffix='.tmp',
                            delete=False) as stream:
        temporary = Path(stream.name)
        ET.ElementTree(metadata).write(stream, encoding='utf-8',
                                       xml_declaration=True)
    try:
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)
    print(f'--- Created asset marker: {marker}')
    return marker


@dataclass(slots=True)
class _EditableMaterial(jms.Material):
    """Keep the Blender assignment through triangle splits and material variants."""
    blender_material: bpy.types.Material | None = None
    uv_names: tuple = ()
    color_names: tuple = ()


class LegacyExportScene(ExportScene):
    legacy_export = True

    object_tag_types = (
        'biped', 'crate', 'creature', 'device_control', 'device_machine',
        'device_terminal', 'effect_scenery', 'equipment', 'giant', 'scenery',
        'vehicle', 'weapon',
    )

    @property
    def supported_object_tag_types(self):
        unsupported = ({'crate', 'device_terminal', 'effect_scenery', 'giant'} if self.target_game == 'halo1'
                       else {'device_terminal', 'effect_scenery', 'giant'} if self.target_game == 'halo2'
                       else set())
        return tuple(tag_type for tag_type in self.object_tag_types if tag_type not in unsupported)

    def __init__(self, *args, **kwargs):
        self.original_cwd = Path.cwd()
        try:
            super().__init__(*args, **kwargs)
        except Exception:
            os.chdir(self.original_cwd)
            raise
        self.target_game = utils.get_project(self.scene_settings.scene_project).game
        self.halo2_water_settings = {}
        self.jms_version, self.ass_version, self.jma_version = VERSIONS[self.target_game]
        self.shader_collections = ShaderCollections(self.tags_dir, self.target_game)
        self.halo3_shader_paths = Halo3ShaderPaths(self.tags_dir, self.target_game)
        self.granny_textures = False
        self.warned_shader_paths = set()
        self.shader_name_cache = {}
        self.halo1_two_sided_shaders = set()
        self.halo1_shader_paths = {}
        self.skipped_legacy_animations = set()

    def create_virtual_tree(self):
        if self.target_game in {'halo3', 'halo3odst'}:
            # Properties are filtered before the virtual meshes are built. H3
            # model render geometry shares one file; any object instance selects
            # ASS. Structure and decorators always use ASS. Collision/physics
            # remain rigid independently of this render-weight policy.
            use_ass = (self.supports_bsp or self.asset_type.name == 'DECORATOR_SET'
                       or any(data[0].get('bungie_mesh_type') == 11
                              for data in self.virtual_scene.object_halo_data.values()))
            self.virtual_scene.configure_weight_compression('ass' if use_ass else 'jms')
        super().create_virtual_tree()

    def prepare_legacy_skeleton(self, animation_only=False):
        self.bones = []
        self.halo1_skeleton = None
        skeleton = self.virtual_scene.skeleton_model
        if skeleton:
            self.bones = [b for b in skeleton.skeleton.bones if isinstance(b.bone, bpy.types.PoseBone)]
            by_name = {b.name: b for b in self.bones}
            parents = {
                b.name: skeleton.skeleton.bones[b.parent_index].name if b.parent_index >= 0 else None
                for b in self.bones
            }
            parents = {name: parent if parent in by_name else None for name, parent in parents.items()}
            if self.target_game == 'halo1':
                self.halo1_skeleton = self.halo1_source_skeleton(parents, animation_only)
            order = ([node[0] for node in self.halo1_skeleton.nodes] if self.halo1_skeleton
                     else legacy_bone_order(parents))
            self.bones = [by_name[name] for name in order]
        self.bone_index = {b.name: i for i, b in enumerate(self.bones)}
        self.bone_world = {b.name: b.matrix_world for b in self.bones}
        self.bone_parents = {}
        if skeleton:
            for bone in self.bones:
                parent = skeleton.skeleton.bones[bone.parent_index] if bone.parent_index >= 0 else None
                self.bone_parents[bone.name] = self.bone_index.get(parent.name, -1) if parent else -1

    def export_legacy(self, single_animation=False):
        halo3_decorator = self.target_game in {'halo3', 'halo3odst'} and self.asset_type.name == 'DECORATOR_SET'
        self.prepare_legacy_skeleton(single_animation or self.asset_type.name in {'ANIMATION', 'SINGLE_ANIMATION'})
        if self.target_game == 'halo1' and self.bones and not single_animation and not self.has_blend_animations():
            self.validate_preserved_halo1_animations()
        grouped = defaultdict(list)
        decorator_names = {}
        decorator_shaders = {}
        particle_nodes = []
        markers = []
        for node in self.virtual_scene.nodes.values():
            foundry_output._raise_if_cancel_requested()
            if node.invalid:
                continue
            if node.props.get('bungie_object_type') == 2:
                if (not single_animation and ('markers' in self.export_tag_types or self.supports_bsp) and
                        self.jms_version < 8201 and
                        node.ob.nwo.marker_type == '_connected_geometry_marker_type_game_instance'):
                    self.warnings.append(f'{node.name}: H1 JMS cannot encode tag-reference markers. Skipping marker')
                    continue
                markers.append(node)
            if self.limit_bsps_to_selection and node.region not in self.selected_bsps:
                continue
            if self.limit_perms_to_selection and node.permutation not in self.selected_permutations and node.props.get('bungie_mesh_type') != 11:
                continue
            if node.mesh is None or node.mesh.invalid:
                if node.props.get('foundry_halo1_instance') and 'structure' in self.export_tag_types:
                    raise ExportCancelled(f'BSP [{node.region}], instanced geometry [{node.name}]: no valid faces')
                continue
            if node.props.get('bungie_mesh_type') == 11 and self.ass_version is None:
                self.warnings.append(f'{node.name}: H1 does not support ASS model instances. Skipping mesh')
                continue
            if node.tag_type not in self.export_tag_types:
                continue
            folder = {'design': 'structure', 'structure': 'structure', 'render': 'render',
                      'collision': 'collision', 'physics': 'physics'}.get(node.tag_type)
            if folder is None:
                self.warnings.append(f'{node.name}: unsupported legacy geometry role {node.tag_type}. Skipping mesh')
                continue
            if self.target_game == 'halo1':
                # H1 Tool scans ``models`` for render geometry and ``physics``
                # for the JMS used by both collision-geometry and physics.
                folder = {'render': 'models', 'collision': 'physics',
                          'physics': 'physics'}.get(folder, folder)
            name = node.region if folder == 'structure' else node.permutation or 'default'
            if self.target_game in {'halo3', 'halo3odst'} and self.asset_type.name == 'PARTICLE_MODEL':
                particle_nodes.append(node)
                continue
            if halo3_decorator:
                if node.ob.nwo.decorator_lod != 'high':
                    raise ExportCancelled(f'{node.name}: Halo 3 decorators use one render model; set its Level of Detail to High')
                grouped[('render', self.asset_name)].append(node)
                continue
            if self.target_game == 'halo2' and self.asset_type.name == 'DECORATOR_SET':
                name = filename(decorator_child_name(node.ob, decorator_names))
                decorator_shaders[name] = decorator_shader_path(node.ob)
                grouped[(folder, name)].append(node)
                continue
            if folder == 'collision' and self.target_game in {'halo3', 'halo3odst'}:
                # H3 collision import info can share vertices between several
                # permutations in one JMS. Splitting files changes Tool's weld
                # candidates and can move clipped collision boundaries.
                name = 'default'
            if folder == 'render' and self.target_game in {'halo3', 'halo3odst'}:
                # Material records carry permutations within a shared render file.
                name = 'default'
            if self.target_game == 'halo2' and folder == 'render' and node.props.get('bungie_mesh_type') != 11:
                # Tool consumes LOD labels per material, but still requires
                # separate source meshes/files to avoid overlapping strips.
                name = node.ob.nwo.mesh_lod + '_' + name
            if self.target_game == 'halo1' and folder == 'models':
                # H1 Tool takes the LOD from the JMS filename, not materials.
                lod_names = {'L1': 'superlow', 'L2': 'low', 'L3': 'medium',
                             'L4': 'high', 'L5': 'superhigh'}
                lod = node.ob.nwo.mesh_lod
                if lod not in lod_names:
                    self.warnings.append(f'{node.name}: Halo 1 does not support LOD {lod}. Skipping mesh')
                    continue
                name = f'{name} {lod_names[lod]}'
            if node.tag_type == 'design' and self.target_game not in {'halo1', 'halo2'}:
                name += '_design'
            if node.props.get('bungie_mesh_type') == 11:
                if self.target_game in {'halo3', 'halo3odst'}:
                    from .halo3_model_instances import instance_scope
                    scope = instance_scope(node, self.render_regions_perms, self.permutations,
                                           self.selected_permutations if self.limit_perms_to_selection else None)
                    if scope is not None and not scope['permutations']:
                        continue
                    variant = copy(node)
                    variant.props = dict(node.props, foundry_instance_scope=scope)
                    if scope is not None:
                        variant.permutation = scope['permutations'][0]
                    grouped[(folder, 'default')].append(variant)
                    continue
                nwo = node.ob.nwo
                listed = {p.name for p in nwo.marker_permutations}
                permutations = [p for p in self.permutations if not nwo.marker_uses_regions or not listed or
                                ((p in listed) != (nwo.marker_permutation_type == 'exclude'))]
                for permutation in permutations:
                    if self.limit_perms_to_selection and permutation not in self.selected_permutations:
                        continue
                    variant = copy(node)
                    variant.permutation = permutation
                    grouped[(folder, filename(permutation))].append(variant)
            else:
                grouped[(folder, filename(name))].append(node)
        if particle_nodes:
            from ..particle_variants import export_groups
            for name, nodes in export_groups(self.scene_settings, particle_nodes):
                grouped[('render', filename(name))].extend(nodes)
        if not single_animation and not grouped and (
                (self.bones and 'skeleton' in self.export_tag_types) or
                (markers and 'markers' in self.export_tag_types)):
            grouped[('models' if self.target_game == 'halo1' else 'render',
                     'default superhigh' if self.target_game == 'halo1' else 'default')] = []
        animations = [animation for animation in self.virtual_scene.animations
                      if hasattr(animation, 'legacy_tracks')]
        geometry_count = 0 if single_animation else len(grouped)
        if self.asset_type.name == 'MULTI_MODEL' and not any(grouped.values()):
            raise ExportCancelled(f'{self.asset_name}: no exportable model geometry in this collection')
        if self.target_game == 'halo1' and geometry_count:
            ensure_invalid_shader(self.tags_dir)
            paths = [str(INVALID_SHADER_PATH), *(slot.material.nwo.shader_path
                     for ob in self.ob_halo_data
                     for slot in getattr(ob, 'material_slots', ())
                     if slot.material is not None)]
            for nodes in grouped.values():
                for node in nodes:
                    for material, _, _ in node.mesh.groups:
                        path = material.shader_path
                        shader_type = getattr(material, 'shader_type', '')
                        if shader_type.startswith('shader'):
                            paths.append(f'{path}.{shader_type}')
            self.shader_collections.reserve_halo1_paths(paths)
            self.shader_name_cache.clear()
        elif geometry_count and self.target_game in {'halo2', 'halo3', 'halo3odst'}:
            # Tool also looks up invalid when it needs its own fallback, even
            # when every exported material already has a valid shader.
            self.shader_collections.material_name(r'shaders\invalid.shader')
        preparation_count = geometry_count + len(animations)
        process = '--- Preparing Intermediary Files'
        with utils.Spinner():
            utils.update_job_count(process, '', 0, preparation_count)
            outputs = []
            skeleton_only_paths = set()
            if not single_animation:
                structure_names = {key_name for (key_folder, key_name) in grouped
                                   if key_folder == 'structure'}
                if len(structure_names) > 1:
                    for marker in markers:
                        if (marker.ob.nwo.marker_type == '_connected_geometry_marker_type_game_instance' and
                                marker.region not in structure_names):
                            raise ExportCancelled(
                                f'{marker.name}: assign this tag-reference marker to one of the '
                                f'exported BSPs ({", ".join(sorted(structure_names))})')
                uses_jmi = self.uses_jmi
                jmi_children = []
                for index, ((folder, name), nodes) in enumerate(grouped.items()):
                    utils.update_job_count(process, '', index, preparation_count)
                    use_ass = self.ass_version is not None and (halo3_decorator or folder == 'structure' or
                        (folder == 'render' and any(n.props.get('bungie_mesh_type') == 11 for n in nodes)))
                    lights = (() if self.target_game in {'halo1', 'halo2'} else
                              tuple(ob for ob, bsp in self.lights.items()
                                    if folder == 'structure' and bsp == name))
                    lightmap_regions = ()
                    if (self.target_game in {'halo3', 'halo3odst'} and folder == 'structure'
                            and any(node.tag_type == 'structure' for node in nodes)):
                        lightmap_regions = tuple(ob for ob, bsp in self.lightmap_regions.items() if bsp == name)
                    ass_markers = ()
                    if folder == 'render':
                        ass_markers = markers
                    elif folder == 'structure':
                        ass_markers = tuple(marker for marker in markers
                                            if len(structure_names) == 1 or marker.region == name)
                    # Keep the actual permutation name for marker inclusion tests;
                    # the LOD suffix belongs only to the output filename.
                    asset_name = name
                    if self.target_game == 'halo1' and folder == 'models':
                        asset_name = (nodes[0].permutation or 'default') if nodes else 'default'
                    elif self.target_game == 'halo2' and folder == 'render' and nodes:
                        asset_name = nodes[0].permutation or 'default'
                    marker_companion = (use_ass and folder == 'render'
                                        and self.target_game in {'halo3', 'halo3odst'})
                    if marker_companion:
                        # Tool assigns scale 1 to ASS markers regardless of
                        # their transforms/display geometry. JMS carries scale.
                        ass_markers = tuple(m for m in markers if m.ob.nwo.marker_type ==
                                            '_connected_geometry_marker_type_game_instance')
                    asset = (self.ass_asset(
                        asset_name, nodes, ass_markers, lights, lightmap_regions,
                        **({'decorator': True} if halo3_decorator else {}))
                        if use_ass else self.jms_asset(asset_name, nodes, markers, folder))
                    if (folder == 'render' and not use_ass
                            and self.asset_type.name in {'ANIMATION', 'SINGLE_ANIMATION'}
                            and not self.granny_animations_mesh):
                        skeleton_only_paths.add(Path(self.asset_path, folder, name + '.jms'))
                    if marker_companion:
                        marker_materials = [jms.Material(m.name, m.variant,
                            *m.region_permutation()) for m in asset.materials]
                        companion = self.jms_asset(asset_name, [],
                            [m for m in markers if m not in ass_markers], 'render',
                            marker_materials=marker_materials)
                        if companion.markers:
                            if self.mirror:
                                mirror_jms(companion)
                            outputs.append((Path(self.asset_path, 'render', name + '_markers.jms'), companion))
                    if self.mirror:
                        (mirror_ass if use_ass else mirror_jms)(asset)
                    if uses_jmi:
                        if folder != 'render' or use_ass:
                            raise ExportCancelled(
                                f'{self.asset_type.name.lower()} JMI children must be render JMS files')
                        child_name = (name if self.asset_type.name == 'DECORATOR_SET' or particle_nodes
                                      else self.asset_name if len(grouped) == 1 else name)
                        child_name = filename(child_name)
                        jmi_children.append(child_name)
                        output_path = Path(
                            self.asset_path, child_name, 'render',
                            child_name + '.jms')
                    else:
                        # Keep the structure role for serialization, but H1 Tool's
                        # structure command reads its JMS from the models folder.
                        output_folder = ('models' if self.target_game == 'halo1'
                                         and folder == 'structure' else folder)
                        output_path = Path(
                            self.asset_path, output_folder,
                            name + ('.ass' if use_ass else '.jms'))
                    outputs.append((output_path, asset))
                if uses_jmi and jmi_children:
                    outputs.append((
                        Path(self.asset_path, self.asset_name + '.jmi'),
                        jmi_text(self.jms_version, jmi_children),
                    ))
                    if self.asset_type.name == 'DECORATOR_SET':
                        outputs.append((decorator_manifest_path(self.asset_path, self.asset_name),
                                        json.dumps(dict(version=1, shaders=decorator_shaders), indent=2)))
            for index, animation in enumerate(animations):
                utils.update_job_count(process, '', geometry_count + index, preparation_count)
                if hasattr(animation, 'legacy_tracks'):
                    if self.target_game == 'halo1' and len(animation.name) >= 32:
                        self.warnings.append(f'{animation.name}: Halo 1 animation names must be shorter than 32 characters. Skipping animation')
                        self.skipped_legacy_animations.add(animation.name)
                        continue
                    try:
                        animation_text = self.jma_text(animation)
                    except ValueError as exc:
                        self.warnings.append(f'{exc}. Skipping animation')
                        self.skipped_legacy_animations.add(animation.name)
                        continue
                    source_name = filename(animation.name.replace(':', ' '))
                    if self.target_game == 'halo1' and self.export_settings.export_mode == 'GRANNY':
                        if warning := halo1_slot_name_warning(source_name):
                            self.virtual_scene.warnings.append(f'{source_name}: {warning}')
                    outputs.append((Path(self.asset_path, 'animations', source_name + self.animation_extension(animation)),
                                    animation_text))
                    if animation.suspension:
                        self.suspension_animations[animation.name.replace(' ', ':')] = animation
            utils.update_job_count(process, '', preparation_count, preparation_count)
        if not outputs and self.skipped_legacy_animations:
            # Nothing to write. Leave existing intermediates and tags untouched.
            self.warnings.append('No supported sources remain. Skipping file cleanup and tag import')
            return False
        if not outputs and single_animation:
            raise ExportCancelled('No JMS, ASS or JMA data matched the export selection')
        if single_animation and self.target_game in {'halo2', 'halo3', 'halo3odst'}:
            if not self.bones:
                raise ExportCancelled('Single-animation export requires an animation rig')
            skeleton = self.jms_asset('foundry_animation_skeleton', [], [], 'render')
            if self.mirror:
                mirror_jms(skeleton)
            output = animation_skeleton(self.asset_path, skeleton, game=self.target_game)
            if output is not None:
                outputs.append(output)
        if len({str(path).casefold() for path, _ in outputs}) != len(outputs):
            raise ExportCancelled('Legacy output names collide; rename the affected BSP, permutation or animation')
        auxiliary_outputs = []
        if self.target_game == 'halo2' and self.asset_type.name in {'MODEL', 'SKY', 'MULTI_MODEL'}:
            if normalized := prepare_halo2_render(outputs):
                self.warnings.append(f'Enabled consistent Precise Position across mixed Halo 2 render '
                                     f'sections ({normalized} affected) to avoid a Tool crash')
        if self.target_game in {'halo3', 'halo3odst'}:
            for path, asset in outputs:
                if isinstance(asset, (jms.JMS, ass.ASS)):
                    auxiliary_outputs.append((halo3_shader_manifest_path(path),
                                              self.halo3_shader_paths.manifest(asset.materials)))
                    if isinstance(asset, jms.JMS) and path.parent.name == 'render':
                        from ..legacy.halo3_animation_bounds import manifest_path, source_manifest
                        auxiliary_outputs.append((manifest_path(path), source_manifest(
                            asset, path in skeleton_only_paths or not (asset.vertices or asset.triangles),
                            maya_order=self.export_settings.legacy_maya_order)))
                if isinstance(asset, ass.ASS) and hasattr(asset, 'instance_scopes'):
                    from .halo3_model_instances import manifest_path
                    auxiliary_outputs.append((manifest_path(path), json.dumps(
                        dict(version=1, instances=asset.instance_scopes), indent=2) + '\n'))
        if self.shader_collections.dirty:
            auxiliary_outputs.append((self.shader_collections.path, self.shader_collections.text()))
        if self.target_game in {'halo3', 'halo3odst'} and self.export_settings.export_animations != 'NONE':
            alias_output = self.animation_alias_output(outputs, single_animation)
            if alias_output is not None:
                auxiliary_outputs.append(alias_output)
        write_outputs(outputs, maya_order=self.export_settings.legacy_maya_order,
                      auxiliary_outputs=auxiliary_outputs, source_root=self.asset_path)
        if single_animation:
            prune_animation_variants(self.asset_path, [path for path, _ in outputs])
        else:
            self.cleanup_intermediates(outputs)
        return True

    def animation_alias_output(self, outputs, single_animation=False):
        """Prepare compiler rules alongside the authored animation sources."""
        from ..legacy.animation_aliases import build_rules, merge_rules
        from ..tags.animation_names import animation_name_key
        written = {animation_name_key(path.stem): path.stem for path, _ in outputs
                   if path.suffix.lower() in ANIMATION_EXTENSIONS}
        if not written:
            return None
        if single_animation:
            from ..single_animation import resolve_settings
            name = Path(bpy.data.filepath).stem
            owner = resolve_settings(self.scene_settings, self.target_game, name)
            owners = [(name, owner)]
        else:
            owners = [(a.name, a) for a in self.scene_settings.animations if a.export_this
                      and a.name not in self.skipped_legacy_animations]
        directory = Path(self.asset_path, 'animations')
        existing = ({animation_name_key(p.stem): p.stem for p in directory.iterdir()
                     if p.is_file() and p.suffix.lower() in ANIMATION_EXTENSIONS}
                    if directory.is_dir() else {})
        active = self.export_settings.export_animations == 'ACTIVE' and not single_animation
        available = {animation_name_key(name): written.get(animation_name_key(name),
                     existing.get(animation_name_key(name))) for name, _ in owners}
        available = {key: name for key, name in available.items() if name is not None
                     and (active or key in written)}
        renames = [(available[animation_name_key(name)], alias.name) for name, owner in owners
                   if animation_name_key(name) in written for alias in owner.animation_renames]
        copies = [(item.source_name, item.name) for item in self.scene_settings.animation_copies]

        def graph_path(name):
            parsed = utils.AnimationName(name, game=self.target_game, warn_invalid=False)
            if parsed.custom:
                return None
            if not parsed.valid:
                raise ValueError(f'Invalid {self.target_game} animation name {name!r}')
            path = [parsed.mode, parsed.weapon_class, parsed.weapon_type, parsed.state]
            if parsed.direction:
                path.extend((parsed.direction, parsed.region))
            if parsed.destination_state:
                path.extend(('2', parsed.destination_mode, parsed.destination_state))
            if parsed.variant:
                path.append(parsed.variant)
            return tuple(part.casefold() for part in path)

        path = directory / 'rename.txt'
        try:
            rules, warnings = build_rules(available.values(), renames, copies, graph_path,
                                          repair_imported_aliases=True)
            self.warnings.extend(warnings)
            text = merge_rules(path.read_text() if path.is_file() else '', rules,
                               available.values(), written.values(), active=active, graph_path=graph_path,
                               warnings=self.warnings)
        except ValueError as exc:
            raise ExportCancelled(f'Cannot export animation renames. {exc}') from exc
        return path, text

    def cleanup_intermediates(self, outputs):
        root = Path(self.asset_path)
        expected = {path for path, _ in outputs}
        # Unsampled animations still belong to the asset during ACTIVE/NONE
        # exports. Include their current extension to remove obsolete variants.
        expected.update(root / 'animations' / (
            filename(animation.name.replace(':', ' ')) + self.animation_extension(animation))
            for animation in self.virtual_scene.animations
            if animation.name not in self.skipped_legacy_animations
            and (self.target_game != 'halo1' or len(animation.name) < 32))
        directories = {root / 'animations': ANIMATION_EXTENSIONS}
        # Geometry output batches are filtered before serialization. Only prune
        # folders for which this batch contains the complete inventory.
        if not self.limit_bsps_to_selection and not self.limit_perms_to_selection:
            roles = self.export_tag_types
            if 'render' in roles:
                directories[root / ('models' if self.target_game == 'halo1' else 'render')] = {'.jms', '.ass'}
            if self.target_game == 'halo1':
                if {'collision', 'physics'} <= roles:
                    directories[root / 'physics'] = {'.jms'}
            else:
                for role in ('collision', 'physics'):
                    if role in roles:
                        directories[root / role] = {'.jms', '.ass'}
            # Prefabs only export structure. Scenarios share this directory
            # with design geometry, so both roles must be included to prune it.
            structure_roles = ({'structure'} if self.asset_type.name in {'PREFAB', 'MULTI_PREFAB'}
                               else {'structure', 'design'})
            if structure_roles <= roles:
                directories[root / 'structure'] = {'.jms', '.ass'}
                if self.target_game == 'halo1':
                    directories[root / 'models'] = {'.jms'}
            if self.uses_jmi and 'render' in roles:
                directories[root] = {'.jmi'}
                # JMI children use one render folder per child, rather than the
                # asset's own render folder. Never descend into another asset.
                for child in root.iterdir():
                    if child.is_dir() and not child.is_symlink() and not any(child.glob('*.sidecar.xml')):
                        directories[child / 'render'] = {'.jms'}
        removed = prune_intermediates(root, expected, directories)
        if self.target_game in {'halo3', 'halo3odst'}:
            for source in removed:
                if source.suffix.lower() in {'.jms', '.ass'}:
                    halo3_shader_manifest_path(source).unlink(missing_ok=True)
                    from ..legacy.halo3_animation_bounds import manifest_path as bounds_manifest_path
                    bounds_manifest_path(source).unlink(missing_ok=True)
                    if source.suffix.lower() == '.ass':
                        from .halo3_model_instances import manifest_path
                        manifest_path(source).unlink(missing_ok=True)

    @property
    def halo3_decorator(self):
        return self.target_game in {'halo3', 'halo3odst'} and self.asset_type.name == 'DECORATOR_SET'

    @property
    def uses_jmi(self):
        return (self.target_game in {'halo2', 'halo3', 'halo3odst'}
                and self.asset_type.name == 'PARTICLE_MODEL'
                or self.target_game == 'halo2' and self.asset_type.name == 'DECORATOR_SET')

    @property
    def halo1_model_type(self):
        if self.target_game == 'halo1' and utils.get_prefs().halo1_use_invader:
            return self.export_settings.halo1_model_type
        return 'gbxmodel'

    def _run_import_tool(self, tool_args, **kwargs):
        """Build patches for the executable this invocation actually selects."""
        if (self.target_game == 'halo1' and tool_args[0] == 'model'
                and utils.get_prefs().halo1_use_invader):
            return utils.run_invader_model(
                tool_args[1], event_level=kwargs.get('event_level'),
                model_type=self.halo1_model_type)
        if kwargs.get('force_tool') or self.target_game == 'halo1':
            tool_type = 'tool'
            kwargs['force_tool'] = True
        elif kwargs.get('force_tool_fast'):
            tool_type = 'tool_fast'
        else:
            tool_type = utils.get_tool_type()
        tool_path = Path(self.project_root, tool_type).with_suffix('.exe')
        kwargs['tool_patches'] = ToolPatcher(tool_path).import_patches(
            self.target_game,
            plane_builder=self.asset_type.name in {'SCENARIO', 'PREFAB'},
        )
        return utils.run_tool(tool_args, **kwargs)

    def prepare_structure_seams(self, sources):
        """Rebuild current seams; return whether all BSPs need updating."""
        triangles = [triangle for source in sources for triangle in ass_seam_triangles(source)]
        self.structure_seams_present = bool(triangles)
        seams = Path(self.tags_dir, self.asset_path_relative,
                     self.asset_name).with_suffix('.structure_seams')
        if not triangles:
            print('--- Skipping structure seams: no seam faces', flush=True)
            scenario_path = seams.with_suffix('.scenario')
            if scenario_path.is_file():
                with ScenarioDocument(scenario_path, tags_root=self.tags_dir,
                                      game=self.target_game, must_exist=True) as scenario:
                    previous = scenario.reference(scenario.tag.root(), 'structure seams')
                    if (previous is not None and previous.RelativePathWithExtension.casefold() ==
                            str(utils.relative_path(seams)).replace('/', '\\').casefold()):
                        # The last seam was removed. Clear both BSP sides in
                        # this export; scenario postprocessing unlinks the tag.
                        return True
            return False
        previous = None
        if seams.is_file():
            try:
                with StructureSeamsDocument(seams, tags_root=self.tags_dir,
                                            game=self.target_game, must_exist=True) as tag:
                    previous = tag.compilation_signature()
            except Exception as error:
                print(f'--- Rebuilding unreadable structure seams: {error}', flush=True)
        print(f'--- Tool processing structure seams: {self.asset_path_relative}', flush=True)
        from ..legacy.seam_geometry import fresh_structure_seams, structure_seam_sources
        # Tool also uses surrounding BSP planes, so matching only the seam
        # faces cannot detect every change. An existing tag seeds its plane
        # solver and can retain different results for identical current input.
        with structure_seam_sources(sources), fresh_structure_seams(seams):
            self._run_import_tool(
                ['structure-seams', self.asset_path_relative],
                event_level=self.export_settings.event_level,
                force_tool=True,
            )
            if not seams.is_file():
                raise ExportCancelled(f'Seam compilation did not create the expected tag: {seams}')
            with StructureSeamsDocument(seams, tags_root=self.tags_dir,
                                        game=self.target_game, must_exist=True) as tag:
                if not any(seam.triangles for seam in tag.read_geometry()):
                    raise ExportCancelled(f'Seam compilation produced no seam geometry: {seams}')
                current = tag.compilation_signature()
        return previous != current

    def write_tags(self, single_animation=False, *, postprocess=False):
        from .halo1_scenario import scenario_preservation
        from .halo2_scenario import scenario_preservation as halo2_scenario_preservation
        from .halo3_scenario import scenario_preservation as halo3_scenario_preservation
        preservation = nullcontext()
        if self.target_game == 'halo1' and (single_animation or self.asset_type.name in {'ANIMATION', 'SINGLE_ANIMATION'}):
            destination = Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.model_animations')
            preservation = preserve_animation_graph(destination)
        quad_only = False
        if self.target_game == 'halo2' and self.asset_type.name == 'DECORATOR_SET':
            destination = Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.decorator_set')
            template = getattr(self.scene_settings, 'template_decorator_set', '').strip()
            template = utils.relative_path(template) if template else ''
            # Use the gathered export scope, also available in Tags Only mode.
            # An invalid or filtered model must still pass normal JMI checks;
            # only a scene without model objects can preserve quad-only data.
            objects = getattr(self, 'export_objects', None)
            if objects is not None and not any(ob.type in VALID_MESHES for ob in objects):
                source = destination if destination.is_file() else Path(self.tags_dir, template) if template else None
                quad_only = source is not None and is_quad_only_decorator(source, self.tags_dir)
            if not quad_only:
                validate_halo2_jmi(Path(self.asset_path, self.asset_name + '.jmi'))
            preservation = particle_model_template(destination, template, self.tags_dir)
        with scenario_preservation(self), halo2_scenario_preservation(self), halo3_scenario_preservation(self), preservation:
            if quad_only:
                print(f'--- Preserved quad-only decorator settings: {destination}')
            else:
                self._write_tags(single_animation)
            if postprocess:
                if self.target_game != 'halo1':
                    self.postprocess_tags()
                elif self.asset_type.name == 'SCENARIO':
                    self.update_scenario_skies()
                    self.export_scenario_decals()
                    self.export_scenario_marker_tags()

    def _write_tags(self, single_animation=False):
        """Compile legacy model sources, then update object tags natively."""
        self._single_animation_import = single_animation
        if self.asset_type.name == 'CINEMATIC':
            self.write_cinematic_graphs()
            return
        supported_asset_types = {'MODEL', 'SKY', 'ANIMATION', 'SINGLE_ANIMATION', 'SCENARIO', 'CAMERA_TRACK_SET', 'MULTI_MODEL'}
        if self.target_game in {'halo2', 'halo3', 'halo3odst'}:
            supported_asset_types.update({'PARTICLE_MODEL', 'DECORATOR_SET'})
            if self.target_game in {'halo3', 'halo3odst'}:
                supported_asset_types.add('CINEMATIC')
        if self.asset_type.name not in supported_asset_types:
            raise ExportCancelled(
                f'Legacy tag writing is not implemented for {self.asset_type.name.lower()} assets')

        print("\n\nWriting Tags")
        print("-----------------------------------------------------------------------\n")
        animation_only = single_animation or self.asset_type.name in {
            'ANIMATION', 'SINGLE_ANIMATION'}
        if self.target_game == 'halo2' and self.asset_type.name in {'MODEL', 'SKY', 'MULTI_MODEL'}:
            validate_halo2_render(Path(self.asset_path, 'render'))
        halo1_tool_options = {}
        halo1_animation_reference = None
        if self.target_game == 'halo1':
            if animation_only:
                halo1_animation_reference = self.halo1_reference_skeleton(animation_only=True)
            if self.asset_type.name == 'SCENARIO':
                sources = []
                for source in sorted(Path(self.asset_path, 'models').glob('*.jms')):
                    bsp, design = self.structure_source_assignment(source)
                    if not design and 'structure' in self.export_tag_types and (
                            not self.limit_bsps_to_selection or bsp in self.selected_bsps):
                        sources.append(source)
                self.halo1_scenario_preservation.prepare(sources)
            # H1 has no usable tool_fast equivalent for these imports.
            halo1_tool_options = {'force_tool': True}
            self.copy_halo1_templates(animation_only)
            if self.asset_type.name == 'SCENARIO':
                destination = Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.scenario')
                if destination.is_file():
                    with ScenarioDocument(destination, tags_root=self.tags_dir, game='halo1', must_exist=True) as scenario:
                        scenario.clear_invalid_sky_references()
        elif self.target_game in {'halo2', 'halo3', 'halo3odst'}:
            self.copy_classic_model_templates(animation_only)
        if self.asset_type.name == 'SCENARIO':
            from ..legacy.wrl import import_updated_reports, report_paths, report_snapshot

            structure_dir = Path(
                self.asset_path, 'models' if self.target_game == 'halo1' else 'structure')
            structure_extension = '.jms' if self.target_game == 'halo1' else '.ass'
            sources = sorted(
                path for path in structure_dir.iterdir()
                if path.is_file() and path.suffix.lower() == structure_extension
            ) if structure_dir.is_dir() else []
            structure_sources, design_sources = [], {}
            for source in sources:
                bsp, is_design = self.structure_source_assignment(source)
                if self.limit_bsps_to_selection and bsp not in self.selected_bsps:
                    continue
                role = 'design' if is_design else 'structure'
                if role not in self.export_tag_types:
                    continue
                if is_design:
                    design_sources[source] = bsp
                else:
                    structure_sources.append(source)
            if not structure_sources and not design_sources:
                if self.limit_bsps_to_selection:
                    raise ExportCancelled(
                        f'No selected BSP {structure_extension} sources were found in {structure_dir}')
                raise ExportCancelled(
                    f'No {structure_extension} structure sources were found in {structure_dir}')
            halo2_preservation = getattr(self, 'halo2_scenario_preservation', None)
            lightprobe_settings = ({source: collect_lightprobe_settings(self, source.stem)
                                    for source in structure_sources}
                                   if self.target_game == 'halo2' else {})
            if halo2_preservation is not None and not halo2_preservation.prepare(structure_sources):
                self.halo2_scenario_preservation = None
            halo3_preservation = getattr(self, 'halo3_scenario_preservation', None)
            if halo3_preservation is not None and not halo3_preservation.prepare(structure_sources, design_sources):
                self.halo3_scenario_preservation = None
            # A template may have seeded the destination already. Check before
            # Tool can create an empty scenario while compiling the BSPs.
            scenario_path = Path(
                self.tags_dir, self.asset_path_relative, self.asset_name
            ).with_suffix('.scenario')
            self.setup_scenario = not scenario_path.is_file()
            if self.target_game == 'halo1' and self.export_settings.material_export != 'NONE':
                self.update_halo1_material_emissives()
            def compile_source(source):
                is_design = source in design_sources
                print(f'--- Tool processing {"design" if is_design else "BSP"}: {source.stem} ({source})', flush=True)
                paths = [source.with_name(source.stem + '_errors.wrl')]
                halo2_reports = {}
                if self.target_game == 'halo2':
                    halo2_reports = report_snapshot(report_paths(self.project_root, source.parent.parent.name))
                elif self.target_game in {'halo3', 'halo3odst'}:
                    paths.extend(report_paths(self.project_root / 'import_errors',
                                              f'{source.parent.parent.name}_{source.stem}'))
                reports = report_snapshot(paths)
                if self.target_game == 'halo1':
                    command = ['structure', self.asset_path_relative, source.stem]
                else:
                    command = [
                        ('structure-new-from-ass' if self.target_game == 'halo2'
                         else 'structure-design' if is_design else 'structure'),
                        source.relative_to(self.data_dir),
                    ]
                if self.target_game == 'halo1' and self.export_settings.halo1_fix_phantom_bsp:
                    command.append('true')
                tool_failed = False
                try:
                    shaders = (self.ensure_halo1_shaders([source], 'shader_environment')
                               if self.target_game == 'halo1' else
                               halo3_shader_import_paths(self.tags_dir, [source], self.target_game)
                               if self.target_game in {'halo3', 'halo3odst'} and not is_design
                               else nullcontext({}))
                    with shaders as expected:
                        self._run_import_tool(
                            command,
                            event_level=self.export_settings.event_level,
                            force_tool=True,
                        )
                        if self.target_game == 'halo1':
                            destination = Path(self.tags_dir, self.asset_path_relative,
                                               source.stem).with_suffix('.scenario_structure_bsp')
                            self.repair_halo1_shader_paths(destination, expected)
                            self.halo1_scenario_preservation.apply_bsp(source.stem)
                        elif self.target_game == 'halo2':
                            destination = Path(self.tags_dir, self.asset_path_relative,
                                               source.stem).with_suffix('.scenario_structure_bsp')
                            # Tool retains authored water definitions when the
                            # last +media plane is removed. Sync absence too,
                            # only after successfully compiling this BSP.
                            write_water_definition(destination, self.tags_dir,
                                                   self.halo2_water_settings.get(source.stem))
                            write_lightprobe_flags(destination, self.tags_dir,
                                                   lightprobe_settings[source])
                        elif self.target_game in {'halo3', 'halo3odst'} and not is_design:
                            destination = Path(self.tags_dir, self.asset_path_relative,
                                               source.stem).with_suffix('.scenario_structure_bsp')
                            repair_halo3_shader_references(
                                destination, self.tags_dir, self.target_game, expected)
                except (subprocess.CalledProcessError, ExportCancelled):
                    tool_failed = True
                    raise
                finally:
                    # Scene restoration has already finished before write_tags.
                    if tool_failed or self.export_settings.import_wrl:
                        transform = (self.context.scene, self.rotation_correction, self.to_halo_scale)
                        import_updated_reports(reports, *transform, mirror=self.mirror)
                        import_updated_reports(halo2_reports, *transform, mirror=self.mirror, bsp_source=source)
                if self.target_game in {'halo3', 'halo3odst'}:
                    destination = Path(self.tags_dir, self.asset_path_relative, source.stem).with_suffix(
                        '.structure_design' if is_design else '.scenario_structure_bsp')
                    if not destination.is_file():
                        raise ExportCancelled(
                            f'Structure compilation did not create the expected tag: {destination}')
                    if is_design:
                        properties = {}
                        for ob, (props, region, _, _) in getattr(self, 'ob_halo_data', {}).items():
                            if region != design_sources[source] or props.get('bungie_mesh_type') != 18:
                                continue
                            direction = props.get('foundry_water_direction', (0., 0., 0.))
                            if self.mirror:
                                direction = (direction[0], -direction[1], direction[2])
                            name = legacy_instance_name(ob.name, props, 18, self.target_game)[1:]
                            properties[name] = (direction, props.get('foundry_water_angle', 0.))
                        if properties:
                            with StructureDesignDocument(destination, tags_root=self.tags_dir,
                                                         game=self.target_game, must_exist=True) as design:
                                design.set_water_properties(properties)
            if self.target_game in {'halo3', 'halo3odst'} and structure_sources:
                # Shared seam changes can invalidate both BSP sides. A selected
                # import must reuse existing seams instead of rebuilding the level.
                if self.limit_bsps_to_selection:
                    print('--- Keeping existing structure seams; export All BSPs to update seams', flush=True)
                else:
                    seam_reports = report_snapshot(report_paths(
                        self.project_root / 'import_errors', f'{structure_sources[0].parent.parent.name}_seams'))
                    with halo3_shader_import_paths(self.tags_dir, structure_sources, self.target_game):
                        seams_failed = False
                        try:
                            self.prepare_structure_seams(structure_sources)
                        except (subprocess.CalledProcessError, ExportCancelled):
                            seams_failed = True
                            raise
                        finally:
                            if seams_failed or self.export_settings.import_wrl:
                                import_updated_reports(seam_reports, self.context.scene,
                                                       self.rotation_correction, self.to_halo_scale, mirror=self.mirror)
            for source in [*structure_sources, *design_sources]:
                compile_source(source)
            self.write_classic_scenario_tag(structure_sources, design_sources)
            self.compiled_prefab_bsps = {self.structure_source_assignment(source)[0] for source in structure_sources}
            return
        if self.halo3_decorator:
            from .halo3_decorators import compile_decorators
            compile_decorators(self)
            return
        if self.asset_type.name in {'PARTICLE_MODEL', 'DECORATOR_SET'}:
            source = Path(self.asset_path, self.asset_name + '.jmi')
            if not source.is_file():
                raise ExportCancelled(
                    f'No JMI source was found for {self.asset_type.name.lower()}: '
                    f'{source}')
            command = ('import-particle-model' if self.asset_type.name == 'PARTICLE_MODEL'
                       else 'import-decorator-set')
            destination = Path(
                self.tags_dir, self.asset_path_relative, self.asset_name
            ).with_suffix(
                '.particle_model' if self.asset_type.name == 'PARTICLE_MODEL'
                else '.decorator_set')
            preservation = nullcontext()
            shader_paths = nullcontext()
            if self.target_game == 'halo2':
                children = validate_halo2_jmi(source)
                setting = 'template_particle_model' if self.asset_type.name == 'PARTICLE_MODEL' else 'template_decorator_set'
                template = getattr(self.scene_settings, setting, '').strip()
                preservation = particle_model_template(
                    destination, utils.relative_path(template) if template else '', self.tags_dir)
            elif self.asset_type.name == 'PARTICLE_MODEL':
                children = validate_halo2_jmi(source, expected_version=VERSIONS[self.target_game][0])
                render_sources = [model for child in children
                                  for model in sorted((source.parent / child / 'render').glob('*.jms'))]
                shader_paths = halo3_shader_import_paths(self.tags_dir, render_sources, self.target_game)
                # H3 particles contain geometry only. This context supplies
                # failure recovery without seeding any source tag blocks.
                preservation = particle_model_template(destination, '', self.tags_dir)
            with preservation, shader_paths:
                decorator_update = (DecoratorUpdate(destination, self.tags_dir, children,
                                      decorator_manifest_path(self.asset_path, self.asset_name))
                                    if self.target_game == 'halo2' and self.asset_type.name == 'DECORATOR_SET' else None)
                self._run_import_tool(
                    [command, str(Path(self.asset_path_relative,
                                       self.asset_name + '.jmi'))],
                    event_level=self.export_settings.event_level,
                )
                if not destination.is_file():
                    raise ExportCancelled(
                        f'{command} did not create the expected tag: {destination}')
                if self.target_game == 'halo2':
                    validate_halo2_jmi_output(destination, self.tags_dir, children)
                elif self.asset_type.name == 'PARTICLE_MODEL':
                    validate_halo3_particle_output(destination, self.tags_dir, self.target_game, children)
                if decorator_update is not None:
                    decorator_update.finish()
            print(f'--- Wrote {destination}')
            return
        if not animation_only:
            if self.target_game == 'halo1':
                models = Path(self.asset_path, 'models')
                physics = Path(self.asset_path, 'physics')
                model_sources = sorted(models.glob('*.jms')) if models.is_dir() else []
                if model_sources:
                    with self.ensure_halo1_shaders(model_sources, 'shader_model') as expected:
                        self._run_import_tool(['model', self.asset_path_relative],
                                       event_level=self.export_settings.event_level,
                                       **halo1_tool_options)
                        base = Path(self.tags_dir, self.asset_path_relative, self.asset_name)
                        destination = base.with_suffix('.' + self.halo1_model_type)
                        if not destination.is_file():
                            raise ExportCancelled(f'Model compilation did not create the expected tag: {destination}')
                        self.repair_halo1_shader_paths(destination, expected)
                if physics.is_dir() and any(physics.glob('*.jms')):
                    # Collision triangles and physics mass points share the
                    # same source folder in H1, but need separate imports.
                    mesh_types = {data[0].get('bungie_mesh_type')
                                  for data in self.ob_halo_data.values()}
                    for role, mesh_type, command in (
                            ('collision', 2, 'collision-geometry'),
                            ('physics', 12, 'physics')):
                        if role not in self.export_tag_types or mesh_type not in mesh_types:
                            continue
                        self._run_import_tool([command, self.asset_path_relative],
                                       event_level=self.export_settings.event_level,
                                       **halo1_tool_options)
            else:
                sources = {}
                render_sources = []
                for role in ('render', 'collision', 'physics'):
                    directory = Path(self.asset_path, role)
                    role_sources = sorted(
                        path for path in directory.iterdir()
                        if path.is_file() and path.suffix.lower() in {'.jms', '.ass'}
                    ) if directory.is_dir() else []
                    sources[role] = bool(role_sources)
                    if role == 'render':
                        render_sources = role_sources
                if self.asset_type.name == 'MULTI_MODEL' and not any(sources.values()):
                    raise ExportCancelled(f'{self.asset_name}: no model geometry sources found in this collection')
                destination = Path(self.tags_dir, self.asset_path_relative,
                                   self.asset_name).with_suffix('.render_model')
                render_sky = (self.asset_type.name == 'SKY'
                              and self.target_game in {'halo3', 'halo3odst'})
                with halo3_shader_import_paths(self.tags_dir, render_sources, self.target_game) as expected:
                    if all(sources.values()) and not render_sky:
                        command = ('bulk-import-model-folder'
                                   if self.target_game == 'halo2' or self.export_settings.lightmap_structure
                                   else 'bulk-import-model-folder-draft')
                        if self.target_game == 'halo2' and self.asset_type.name == 'MULTI_MODEL':
                            kind = self.scene_settings.halo2_multi_model_type
                            command = f'bulk-import-{kind if kind == "scenery" else "crates"}-folder'
                        self._run_import_tool([command, self.asset_path_relative],
                                       event_level=self.export_settings.event_level)
                        repair_halo3_shader_references(
                            destination, self.tags_dir, self.target_game, expected)
                    else:
                        # Bulk import attempts all three components even when a
                        # source folder is empty or absent, producing Tool errors.
                        for role, present in sources.items():
                            if not present:
                                continue
                            command = ['render-sky' if render_sky and role == 'render' else role,
                                       self.asset_path_relative]
                            if (role == 'render' and self.target_game in {'halo3', 'halo3odst'}
                                    and not render_sky):
                                command.append('final' if self.export_settings.lightmap_structure else 'draft')
                            self._run_import_tool(command, event_level=self.export_settings.event_level)
                            if role == 'render':
                                repair_halo3_shader_references(
                                    destination, self.tags_dir, self.target_game, expected)
                        # Individual imports only create component tags; bulk
                        # import would also create and link the parent model tag.
                        model_path = Path(self.tags_dir, self.asset_path_relative,
                                          self.asset_name).with_suffix('.model')
                        with ModelTag(path=model_path) as model:
                            model.set_asset_paths()
                if self.asset_type.name == 'MULTI_MODEL':
                    base = Path(self.tags_dir, self.asset_path_relative, self.asset_name)
                    for role, present in sources.items():
                        component = base.with_suffix('.' + role + '_model')
                        if present and not component.is_file():
                            raise ExportCancelled(
                                f'Model compilation did not create the expected tag: {component}')
                if sources['render'] and self.target_game in {'halo3', 'halo3odst'}:
                    from .halo3_model_instances import apply_instance_scopes
                    apply_instance_scopes(destination, self.tags_dir, self.target_game, render_sources)

        animation_dir = Path(self.asset_path, 'animations')
        animation_sources = ([path for path in animation_dir.iterdir()
                              if path.is_file() and path.suffix.lower().startswith('.jm')]
                             if animation_dir.is_dir() else [])
        import_animations = (single_animation or self.has_blend_animations()) and bool(animation_sources)
        graph_extension = ('model_animations' if self.target_game == 'halo1'
                           else 'model_animation_graph')
        graph_path = Path(self.tags_dir, self.asset_path_relative,
                          self.asset_name).with_suffix('.' + graph_extension)
        if import_animations:
            if halo1_animation_reference and self.export_settings.export_mode == 'FULL':
                # All selected sources were just written in the target order. A
                # differently ordered seed graph can cause Tool to reject them.
                self.check_halo1_animation_graph(graph_path, halo1_animation_reference, repair=True)
            from ..legacy.halo3_animation_ik import TemplateIk
            from ..legacy.halo3_animation_bounds import TemplateNodeBounds
            template = getattr(self.scene_settings, 'template_model_animation_graph', '').strip()
            ik_preservation = TemplateIk.capture(
                graph_path, utils.relative_path(template) if template else '',
                self.tags_dir, self.target_game)
            bounds_preservation = TemplateNodeBounds.capture(
                graph_path, utils.relative_path(template) if template else '',
                self.tags_dir, self.target_game, self.asset_path)
            self.write_animation_compression(graph_path, single_animation)
            if self.target_game in {'halo3', 'halo3odst'} and graph_path.is_file():
                from ..legacy.halo3_animation_cache import invalidate_replacement_formats
                try:
                    with AnimationGraphTag(graph_path) as graph:
                        changed_formats = invalidate_replacement_formats(graph, animation_dir)
                except ValueError as exc:
                    raise ExportCancelled(f'Cannot prepare replacement animation formats: {exc}') from exc
                if changed_formats:
                    print(f'--- Rebuilding {len(changed_formats)} replacement animation(s) for source format changes')
            command = 'animations' if self.target_game == 'halo1' else 'model-animations'
            animation_tool_options = dict(halo1_tool_options)
            if self.target_game == 'halo1':
                for source in sorted(animation_sources, key=lambda path: path.name.casefold()):
                    if source.suffix.lower() in ANIMATION_EXTENSIONS:
                        if warning := halo1_slot_name_warning(source.stem):
                            utils.print_warning(f'{source.name}: {warning}')
                # H1 asks whether to save the graph after animations have been
                # removed. The output viewer has no interactive stdin.
                animation_tool_options['input_data'] = b'y\n'
            self._run_import_tool([command, self.asset_path_relative],
                           event_level=self.export_settings.event_level,
                           **animation_tool_options)
            # New animations only acquire tag entries on the first import.
            # Compile again if their requested compression differs from Tool's default.
            if self.write_animation_compression(graph_path, single_animation):
                self._run_import_tool([command, self.asset_path_relative],
                               event_level=self.export_settings.event_level,
                               **animation_tool_options)
            if ik_preservation is not None:
                changed_ik = ik_preservation.restore()
                if changed_ik:
                    print(f'--- Restored IK bindings in {changed_ik} animation graph table(s)')
            if bounds_preservation is not None:
                changed_bounds = bounds_preservation.restore()
                if changed_bounds:
                    print(f'--- Restored geometry bounds for {changed_bounds} animation graph node(s)')
        elif self.target_game == 'halo1' and graph_path.is_file():
            self.write_animation_compression(graph_path, single_animation)
        if halo1_animation_reference:
            self.check_halo1_animation_graph(
                graph_path, halo1_animation_reference,
                repair=not import_animations or self.export_settings.export_mode == 'FULL')
        if import_animations and self.target_game in {'halo3', 'halo3odst'}:
            self.write_classic_animation_settings(graph_path, single_animation)
        if import_animations or (self.scene_settings.blend_screens_from_blender
                                 and graph_path.is_file()):
            self.write_classic_animation_events()
        if import_animations:
            self.write_vehicle_suspension(graph_path)
        if self.target_game == 'halo1' and graph_path.is_file() and not animation_only:
            self.validate_halo1_animation_skeleton()
        if self.asset_type.name in {'MODEL', 'SKY', 'MULTI_MODEL'}:
            self.write_object_tags()

    def write_classic_animation_settings(self, graph_path: Path, single_animation=False) -> None:
        """Write selected authored settings without relying on GR2 sampling state."""
        if self.export_settings.export_animations == 'NONE':
            return
        if single_animation:
            from ..single_animation import PLAYBACK_SETTING_NAMES, resolve_settings
            name = Path(bpy.data.filepath).stem
            settings = resolve_settings(self.scene_settings, self.target_game, name)
            animations = [SimpleNamespace(name=name, export_this=True,
                **{key: getattr(settings, key) for key in PLAYBACK_SETTING_NAMES})]
        else:
            animations = list(self.scene_settings.animations)
            if self.export_settings.export_animations == 'ACTIVE':
                index = self.scene_settings.active_animation_index
                animations = animations[index:index + 1] if index >= 0 else []

        def key(name):
            return filename(name.replace(':', ' ')).casefold()

        if self.export_settings.export_mode == 'TAGS':
            # Tags Only has no sampled animations. Match the selected owners to
            # existing intermediates; unrelated disk clips retain their settings.
            directory = Path(self.asset_path, 'animations')
            available = {path.stem.casefold() for path in directory.iterdir()
                         if path.is_file() and path.suffix.lower() in ANIMATION_EXTENSIONS}
        else:
            available = {key(animation.name) for animation in self.virtual_scene.animations
                         if hasattr(animation, 'legacy_tracks')}
        skipped = {key(name) for name in self.skipped_legacy_animations}
        selected = [animation for animation in animations
                    if animation.export_this and animation.author_type == 'BLENDER'
                    and key(animation.name) in available and key(animation.name) not in skipped]
        if selected:
            with AnimationGraphTag(graph_path) as graph:
                graph.set_animation_settings(selected)
            print(f'--- Updated playback settings for {len(selected)} animation(s) in {graph_path}')

    def write_animation_compression(self, graph_path: Path, single_animation=False) -> bool:
        if self.target_game != 'halo1' and not graph_path.is_file():
            return False
        with AnimationGraphTag(graph_path, tag_must_exist=False) as graph:
            if self.target_game == 'halo1':
                graph.set_halo1_compression(self.scene_settings.compress_all_animations,
                                           self.scene_settings.force_idle_compression)
            else:
                if single_animation:
                    from ..single_animation import resolve_settings
                    settings = resolve_settings(self.scene_settings, self.target_game, Path(bpy.data.filepath).stem)
                    animations = [SimpleNamespace(name=Path(bpy.data.filepath).stem,
                                                  compression=settings.compression)]
                else:
                    animations = list(self.scene_settings.animations)
                    if self.export_settings.export_animations == 'ACTIVE':
                        index = self.scene_settings.active_animation_index
                        animations = animations[index:index + 1] if index >= 0 else []
                    animations = [animation for animation in animations
                                  if animation.export_this
                                  and animation.name not in self.skipped_legacy_animations]
                graph.set_compression(animations, self.scene_settings.forced_animation_compression)
            return graph.tag_has_changes

    def has_blend_animations(self):
        """Disk intermediates alone must never opt an asset into animation import."""
        if self.export_settings.export_animations == 'NONE':
            return False
        animations = self.scene_settings.animations
        if self.export_settings.export_animations == 'ACTIVE':
            index = self.scene_settings.active_animation_index
            return (0 <= index < len(animations) and animations[index].export_this
                    and animations[index].name not in self.skipped_legacy_animations
                    and (self.target_game != 'halo1' or len(animations[index].name) < 32))
        return any(animation.export_this and animation.name not in self.skipped_legacy_animations
                   and (self.target_game != 'halo1' or len(animation.name) < 32)
                   for animation in animations)

    def halo1_template_reference(self, field):
        for kind in self.supported_object_tag_types:
            template = getattr(self.scene_settings, 'template_' + kind, '').strip()
            if not template or not getattr(self.scene_settings, 'output_' + kind, False):
                continue
            path = Path(self.tags_dir, utils.relative_path(template))
            if path.is_file():
                with TagDocument(path, tags_root=self.tags_dir, game='halo1', must_exist=True) as tag:
                    reference = tag.reference(tag.tag.root(), field)
                    if reference:
                        return reference.RelativePathWithExtension
        return ''

    def halo1_graph_reference_path(self):
        path = Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.model_animations')
        if path.is_file():
            return path
        template = (self.scene_settings.template_model_animation_graph.strip()
                    or self.halo1_template_reference('animation graph'))
        return Path(self.tags_dir, utils.relative_path(template)) if template else path

    def halo1_graph_reference_skeleton(self):
        path = self.halo1_graph_reference_path()
        if path.is_file():
            with TagDocument(path, tags_root=self.tags_dir, game='halo1', must_exist=True) as graph:
                if skeleton := Halo1Skeleton.from_graph(graph):
                    return graph.path, skeleton
        return None

    def halo1_reference_skeleton(self, animation_only):
        """Find the tag that defines node order for this export."""
        first_person = animation_only and self.scene_settings.asset_animation_type == 'first_person'
        if first_person:
            # The first-person graph contains the combined arms and weapon hierarchy.
            if reference := self.halo1_graph_reference_skeleton():
                return reference

        template = self.scene_settings.template_render_model.strip()
        if not template:
            from ..tags.imported_templates import native_node_order_source
            template = native_node_order_source(self.scene_settings, self.main_armature, self.target_game)
        template = template or self.halo1_template_reference('model')
        model_path = Path(self.tags_dir, self.asset_path_relative, self.asset_name).with_suffix('.' + self.halo1_model_type)
        if template:
            template_path = Path(self.tags_dir, utils.relative_path(template))
            if template_path.is_file():
                model_path = template_path
        if model_path.is_file():
            with TagDocument(model_path, tags_root=self.tags_dir, game='halo1', must_exist=True) as tag:
                return tag.path, Halo1Skeleton.from_document(tag)

        if animation_only and not first_person:
            return self.halo1_graph_reference_skeleton()
        return None

    def halo1_source_skeleton(self, parents, animation_only):
        reference = self.halo1_reference_skeleton(animation_only)
        if reference is None:
            return None
        path, skeleton = reference
        if skeleton.matches_parents(parents):
            return skeleton
        if animation_only:
            setting = ('the Animation tag template' if Path(path).suffix == '.model_animations'
                       else 'Original Render Model')
            raise ExportCancelled(
                f'The exported Halo 1 armature does not match the node hierarchy in {path}. '
                f'Use the matching armature or check {setting}.')
        return None

    def validate_preserved_halo1_animations(self):
        """Reject changed skeletons before overwriting model/intermediate files."""
        path = self.halo1_graph_reference_path()
        if not path.is_file():
            return
        nodes = [jms.Node(b.name, self.bone_parents[b.name], jms.Transform((0, 0, 0, 1), (0, 0, 0)))
                 for b in self.bones]
        checksum = self.legacy_node_checksum(nodes)
        nodes = (self.halo1_skeleton.apply(nodes) if self.halo1_skeleton else
                 hierarchy(nodes, halo1=True, maya_order=self.export_settings.legacy_maya_order))
        with TagDocument(path, tags_root=self.tags_dir, game='halo1', must_exist=True) as graph:
            validate_animation_skeleton(graph, [(n.name, n.parent, n.child, n.sibling) for n in nodes], checksum)

    def check_halo1_animation_graph(self, path, reference, *, repair=False):
        if not path.is_file():
            return
        reference_path, skeleton = reference
        with TagDocument(path, tags_root=self.tags_dir, game='halo1', must_exist=True) as graph:
            try:
                repaired = repair and repair_animation_graph(graph, skeleton)
                validate_animation_skeleton(graph, skeleton.nodes, skeleton.checksum)
            except ExportCancelled as exc:
                if repair:
                    raise ExportCancelled(f'Cannot align {graph.path} with {reference_path}. {exc}') from exc
                raise ExportCancelled(
                    f'{graph.path} is incompatible with {reference_path}. '
                    'Check Original Render Model and run Full Export with All Animations.') from exc
        if repaired:
            print(f'--- Matched Halo 1 animation graph nodes to {reference_path}')

    def validate_halo1_animation_skeleton(self, model_path=None, animation_path=None):
        """Never silently accept a template graph with incompatible node indices."""
        base = Path(self.tags_dir, self.asset_path_relative, self.asset_name)
        model_path = Path(model_path) if model_path else base.with_suffix('.' + self.halo1_model_type)
        animation_path = Path(animation_path) if animation_path else base.with_suffix('.model_animations')
        if not model_path.is_file() or not animation_path.is_file():
            return
        with TagDocument(model_path, tags_root=self.tags_dir, game='halo1', must_exist=True) as model, \
                TagDocument(animation_path, tags_root=self.tags_dir, game='halo1', must_exist=True) as graph:
            validate_animation_skeleton(graph, node_records(model),
                                        model.value(model.tag.root(), 'node list checksum'))

    def _model_template_components(self):
        """Match the component source folders consumed by classic Tool imports."""
        components = set()
        animation_only = (getattr(self, '_single_animation_import', False)
                          or self.asset_type.name in {'ANIMATION', 'SINGLE_ANIMATION'})
        if not animation_only:
            mesh_types = {data[0].get('bungie_mesh_type')
                          for data in self.ob_halo_data.values()}
            for role, mesh_type in (('render', 3), ('collision', 2), ('physics', 12)):
                folder = ({'render': 'models', 'collision': 'physics', 'physics': 'physics'}[role]
                          if self.target_game == 'halo1' else role)
                directory = Path(self.asset_path, folder)
                extensions = {'.jms'} if self.target_game == 'halo1' else {'.jms', '.ass'}
                if not directory.is_dir() or not any(
                        path.is_file() and path.suffix.lower() in extensions
                        for path in directory.iterdir()):
                    continue
                if (self.target_game == 'halo1' and role != 'render'
                        and (role not in self.export_tag_types or mesh_type not in mesh_types)):
                    continue
                components.add(role + '_model')
        animation_dir = Path(self.asset_path, 'animations')
        if ((getattr(self, '_single_animation_import', False) or self.has_blend_animations())
                and animation_dir.is_dir() and any(
                    path.is_file() and path.suffix.lower().startswith('.jm')
                    for path in animation_dir.iterdir())):
            components.add('model_animation_graph')
        return components

    def copy_classic_model_templates(self, animation_only=False):
        """Seed missing H2/H3/ODST model tags before Tool imports them."""
        multi_model = self.asset_type.name == 'MULTI_MODEL'
        if not multi_model and self.asset_type.name not in {'MODEL', 'SKY', 'ANIMATION', 'SINGLE_ANIMATION'}:
            return
        templates = [('template_model_animation_graph', 'model_animation_graph')]
        if not animation_only and (self.asset_type.name in {'MODEL', 'SKY'} or multi_model):
            templates.extend((
                ('template_model', 'model'),
                ('template_render_model', 'render_model'),
                ('template_collision_model', 'collision_model'),
                ('template_physics_model', 'physics_model'),
            ))
            if multi_model:
                # Bulk Tool commands create the object tag themselves. Seed its
                # explicit template first so those defaults do not hide it.
                kind = (self.scene_settings.halo2_multi_model_type
                        if self.target_game == 'halo2' else 'crate')
                templates.append(('template_' + kind, kind))
        base = Path(self.tags_dir, self.asset_path_relative, self.asset_name)
        template_components = (self._model_template_components()
                               if self.asset_type.name == 'MODEL' else None)
        copies = []
        for setting, extension in templates:
            if (template_components is not None and extension != 'model'
                    and extension not in template_components
                    and not self.scene_settings.copy_referenced_tags):
                continue
            template = getattr(self.scene_settings, setting, '').strip()
            if not template:
                continue
            source = Path(self.tags_dir, utils.relative_path(template))
            destination = base.with_suffix('.' + extension)
            if destination.is_file():
                continue
            if not source.is_file():
                utils.print_warning(f'Tag template does not exist: {source}')
                continue
            copies.append((source, destination))
        for source, destination in copies:
            destination.parent.mkdir(parents=True, exist_ok=True)
            utils.copy_file(source, destination)
            print(f'--- Loaded template {destination}')

    def copy_halo1_templates(self, animation_only=False):
        """Seed H1 tags before compilation; explicit component templates win."""
        templates = {}
        component_fields = {
            'model': self.halo1_model_type,
            'animation graph': 'model_animations',
            'collision model': 'model_collision_geometry',
            'physics': 'physics',
        }
        if self.asset_type.name in {'MODEL', 'ANIMATION', 'SINGLE_ANIMATION', 'SCENARIO'}:
            outputs = {'scenario'} if self.asset_type.name == 'SCENARIO' else {
                kind for kind in self.supported_object_tag_types
                if getattr(self.scene_settings, 'output_' + kind, False)
            }
            for kind in sorted(outputs):
                if kind == 'scenario':
                    if (preservation := getattr(self, 'halo1_scenario_preservation', None)) is not None and preservation.template is not None:
                        templates[kind] = preservation.template
                    continue
                template = getattr(self.scene_settings, 'template_' + kind, '').strip()
                if not template:
                    continue
                source = Path(self.tags_dir, utils.relative_path(template))
                if not source.is_file():
                    utils.print_warning(f'Tag template does not exist: {source}')
                    continue
                if not animation_only:
                    templates[kind] = source
                if kind != 'scenario':
                    with TagDocument(source, tags_root=self.tags_dir, game='halo1',
                                     must_exist=True) as tag:
                        for field, extension in component_fields.items():
                            ref = tag.reference(tag.tag.root(), field)
                            if ref and (not animation_only or extension == 'model_animations'):
                                templates.setdefault(extension, Path(ref.Filename))

        for setting, extension in (
            ('template_render_model', self.halo1_model_type),
            ('template_collision_model', 'model_collision_geometry'),
            ('template_physics_model', 'physics'),
            ('template_model_animation_graph', 'model_animations'),
        ):
            if animation_only and extension != 'model_animations':
                continue
            template = getattr(self.scene_settings, setting, '').strip()
            if template:
                templates[extension] = Path(self.tags_dir, utils.relative_path(template))

        # Validate and read the complete batch before replacing destinations.
        # Reading first also handles templates that are another output's source.
        copies = []
        base = Path(self.tags_dir, self.asset_path_relative, self.asset_name)
        template_components = (self._model_template_components()
                               if self.asset_type.name == 'MODEL' else None)
        component_types = {
            self.halo1_model_type: 'render_model',
            'model_collision_geometry': 'collision_model',
            'physics': 'physics_model',
            'model_animations': 'model_animation_graph',
        }
        for extension, source in templates.items():
            if (template_components is not None and extension in component_types
                    and component_types[extension] not in template_components
                    and not self.scene_settings.copy_referenced_tags):
                continue
            destination = base.with_suffix('.' + extension)
            if extension == 'scenario' and destination.is_file():
                # Existing output edits win over the original import template.
                continue
            if (extension == 'model_animations' and destination.is_file()
                    and (not self.has_blend_animations()
                         or not any(Path(self.asset_path, 'animations').glob('*.jm*')))):
                # Tool will not rebuild this graph. Keep its compiled skeleton
                # instead of replacing it with the template's old indices.
                continue
            if not source.is_file():
                utils.print_warning(f'Tag template does not exist: {source}')
                continue
            if extension in {'model', 'gbxmodel'} and source.suffix.lower() != '.' + extension:
                raise ExportCancelled(
                    f'Halo 1 model template must be a .{extension} tag for the selected '
                    f'export format: {source}')
            if source.resolve() != destination.resolve():
                copies.append((destination, source.read_bytes()))
        for destination, data in copies:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            try:
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
            print(f'--- Loaded template {destination}')

    def prepare_halo2_water(self):
        """Resolve the single water definition allowed in each exported H2 BSP."""
        self.halo2_water_settings = {}
        if self.asset_type.name != 'SCENARIO' or 'structure' not in self.export_tag_types:
            return
        owners = {}
        water_objects = defaultdict(list)
        for ob, (props, region, permutation, _) in self.ob_halo_data.items():
            if props.get('bungie_mesh_type') != 17:
                continue
            if self.limit_bsps_to_selection and region not in self.selected_bsps:
                continue
            if self.limit_perms_to_selection and permutation not in self.selected_permutations:
                continue
            settings = water_settings(ob.nwo)
            shader = settings['shader'].strip()
            settings['shader'] = utils.relative_path(shader) if shader else ''
            if settings['shader'] and Path(settings['shader']).suffix.lower() != '.shader':
                raise ExportCancelled(f'{ob.name}: Halo 2 water requires a .shader tag')
            previous = self.halo2_water_settings.get(region)
            if previous is not None and previous != settings:
                raise ExportCancelled(
                    f'BSP [{region}] has conflicting water settings on [{owners[region]}] '
                    f'and [{ob.name}]. Halo 2 supports one water definition per BSP; '
                    'use matching water settings on these objects.')
            self.halo2_water_settings[region] = settings
            owners[region] = ob.name
            water_objects[region].append(ob)
        for region, objects in water_objects.items():
            try:
                self.halo2_water_settings[region]['height'] = water_plane_height(
                    objects, self.halo_transform_scale, self.depsgraph)
            except ValueError as error:
                raise ExportCancelled(f'BSP [{region}]: {error}') from error

    def prepare_halo2_material_emissives(self, allow_localize=True):
        """Resolve asset shader paths before ASS allocates shader collections."""
        folder = asset_shader_folder(self.scene_settings.sidecar_path, self.data_dir, self.tags_dir)
        requested = {}
        for ob in self.ob_halo_data:
            for slot in getattr(ob, 'material_slots', ()):
                material = slot.material
                if material is None:
                    continue
                prop = next((p for p in material.nwo.material_props if p.type == 'emissive'), None)
                if prop is None or not material.nwo.shader_path.strip():
                    continue
                path = utils.relative_path(material.nwo.shader_path)
                if not self.can_update_material_shader(path):
                    continue
                source = shader_environment_path(path, self.tags_dir, 'halo2')
                values = (float(prop.material_lighting_emissive_power), tuple(prop.material_lighting_emissive_color))
                if source in requested and requested[source][0] != values:
                    raise ExportCancelled(f'Materials sharing {source} have conflicting emissive power or color')
                requested.setdefault(source, (values, set()))[1].add(material)
        for source, ((power, color), materials) in requested.items():
            if source.parent != folder and not allow_localize:
                raise ExportCancelled('Run a full export to localize Halo 2 emissive shaders and update ASS references')
            target, _ = localize_shader_environment(source, folder, self.tags_dir, 'halo2')
            path = str(target.relative_to(Path(self.tags_dir).resolve()))
            write_material_emissive(path, self.tags_dir, power, color, 'halo2')
            for material in materials:
                material.nwo.shader_path = path

    def prepare_halo1_material_shaders(self, shader_type):
        """Convert model tags for scenarios; models accept either opaque class."""
        if shader_type != 'shader_environment' or self.export_settings.material_export == 'NONE':
            return {}
        conversions = getattr(self, 'halo1_shader_conversions', {})
        self.halo1_shader_conversions = conversions
        for ob in self.ob_halo_data:
            for slot in getattr(ob, 'material_slots', ()):
                material = slot.material
                if material is None:
                    continue
                path = utils.relative_path(material.nwo.shader_path.strip())
                source = Path(path)
                if (source.suffix.lower() != '.shader_model'
                        or not (Path(self.tags_dir) / source).is_file()):
                    continue
                if source not in conversions:
                    try:
                        conversions[source] = convert_shader(source, self.tags_dir, '.' + shader_type)
                    except (OSError, RuntimeError, ValueError) as error:
                        raise ExportCancelled(f'{material.name}: could not convert shader: {error}') from error
                    self.created_material_shader_paths.add((self.tags_dir / conversions[source]).resolve())
                    print(f'--- Converted {source} to {conversions[source]}')
                material.nwo.shader_path = str(conversions[source])
        return conversions

    def update_halo1_material_emissives(self) -> None:
        """Apply material emission to the selected shader paths."""
        requested = {}
        for ob in self.ob_halo_data:
            for slot in getattr(ob, 'material_slots', ()):
                material = slot.material
                if material is None:
                    continue
                prop = next((item for item in material.nwo.material_props
                             if item.type == 'emissive'), None)
                if prop is None:
                    continue
                if not material.nwo.shader_path.strip():
                    continue
                tag_path = utils.relative_path(material.nwo.shader_path)
                if not self.can_update_material_shader(tag_path):
                    continue
                shader_path = shader_environment_path(tag_path, self.tags_dir, 'halo1')
                key = str(shader_path).casefold()
                values = (float(prop.material_lighting_emissive_power),
                          tuple(float(channel) for channel in prop.material_lighting_emissive_color[:3]))
                previous = requested.get(key)
                if previous is not None and previous[1] != values:
                    raise ExportCancelled(
                        f'{material.name}: materials sharing {tag_path} have conflicting emissive values')
                requested[key] = (tag_path, values)

        for tag_path, (power, color) in requested.values():
            if write_material_emissive(tag_path, self.tags_dir, power, color):
                print(f'--- Updated emissive shader {tag_path}')

    def ensure_halo1_shaders(self, source_paths: list[Path], shader_type: str):
        """Resolve JMS names to selected paths, providing temporary Tool aliases."""
        if self.target_game != 'halo1':
            return nullcontext({})
        conversions = self.prepare_halo1_material_shaders(shader_type)
        ensure_invalid_shader(self.tags_dir)
        if conversions or not self.shader_collections.halo1_names_reserved:
            self.shader_collections.reserve_halo1_paths(
                [str(INVALID_SHADER_PATH), *map(str, conversions), *map(str, conversions.values()),
                 *map(str, getattr(self, 'halo1_shader_paths', {}).values()),
                 *(slot.material.nwo.shader_path for ob in self.ob_halo_data
                 for slot in getattr(ob, 'material_slots', ()) if slot.material is not None)])
        candidates = defaultdict(set)
        fallback_name = self.shader_collections.material_name(INVALID_SHADER_PATH).casefold()
        candidates[fallback_name].add(INVALID_SHADER_PATH)
        for name, path in getattr(self, 'halo1_shader_paths', {}).items():
            candidates[name].add(conversions.get(Path(path), path))
        # Tags Only can compile JMS written before the material was converted.
        for original, converted in conversions.items():
            candidates[self.shader_collections.material_name(str(original)).casefold()].add(converted)
            candidates[halo1_shader_lookup(original.stem, model=shader_type == 'shader_model')].add(converted)
        for ob in self.ob_halo_data:
            for slot in getattr(ob, 'material_slots', ()):
                material = slot.material
                if material is None:
                    continue
                path = material.nwo.shader_path.strip()
                try:
                    target = shader_environment_path(utils.relative_path(path), self.tags_dir) if path else None
                except (OSError, ValueError):
                    target = None
                if target is None:
                    continue
                wanted = target.relative_to(Path(self.tags_dir).resolve())
                name = self.shader_collections.material_name(path)
                candidates[name.casefold()].add(wanted)
                # Tags Only may use JMS from before full-path aliases existed.
                old_key = halo1_shader_lookup(target.stem, model=shader_type == 'shader_model')
                if old_key != fallback_name:
                    candidates[old_key].add(wanted)
        expected = {}
        for source in source_paths:
            asset = jms.JMS.from_file(source)
            rewritten = False
            for material in asset.materials:
                if shader_type == 'shader_environment' and is_halo1_bsp_special_material(material.name):
                    continue
                name = halo1_shader_lookup(material.name, model=shader_type == 'shader_model')
                paths = candidates.get(name, {INVALID_SHADER_PATH})
                if len(paths) != 1:
                    raise ExportCancelled(
                        f'{source.name}: shader name {material.name!r} has multiple selected paths. '
                        'Run a full export to distinguish these shaders in JMS')
                wanted = next(iter(paths))
                # Tags Only can reuse old fallbacks or leave model shaders unconverted.
                if (wanted == LEGACY_INVALID_SHADER_PATH or
                        (shader_type == 'shader_environment' and wanted.suffix.lower() == '.shader_model')):
                    wanted = INVALID_SHADER_PATH
                original_name = name
                if wanted == INVALID_SHADER_PATH or wanted in conversions.values():
                    # Persist the resolved name for later Tags Only exports.
                    name = self.shader_collections.material_name(wanted).casefold()
                    flags = (material.name[len(material.name.rstrip(HALO1_BSP_FLAGS)):]
                             if shader_type == 'shader_environment' else '')
                    replacement = name + flags
                    if material.name != replacement:
                        material.name = replacement
                        rewritten = True
                filename(name + Path(wanted).suffix)
                previous = expected.get(name)
                if previous is not None and previous != wanted:
                    raise ExportCancelled(f'{source.name}: conflicting shader paths for {name}')
                expected[name] = wanted
                # Model JMS has no face-side flags; update the selected shader.
                if (shader_type == 'shader_model' and Path(wanted).suffix.lower() == '.shader_model'
                        and self.can_update_material_shader(wanted)
                        and (name in self.halo1_two_sided_shaders or original_name in self.halo1_two_sided_shaders)):
                    with TagDocument(wanted, tags_root=self.tags_dir, game='halo1', must_exist=True) as shader:
                        properties = shader.required_field(shader.tag.root(), 'properties').as_struct()
                        flags = shader.required_field(properties, 'flags')
                        if not flags.get_flag('two sided'):
                            flags.set_flag('two sided', True)
                            shader.tag_has_changes = True
            if rewritten:
                with source.open('w', encoding='utf-8') as stream:
                    write_jms(asset, stream)
        return shader_import_paths(self.tags_dir, expected)

    def repair_halo1_shader_paths(self, destination, expected):
        try:
            changed = repair_shader_references(destination, self.tags_dir, expected)
        except (OSError, ValueError) as error:
            raise ExportCancelled(str(error)) from error
        # if changed:
        #     print(f'--- Corrected {changed} shader reference(s) in {destination}')

    def halo1_object_references(self, base, object_template=''):
        """Resolve components from the asset, never from stale output files alone."""
        mesh_types = {data[0].get('bungie_mesh_type') for data in self.ob_halo_data.values()}
        present = {
            'model': bool(mesh_types.intersection({3, 11})),
            'collision model': 2 in mesh_types,
            'physics': 12 in mesh_types,
            'animation graph': any(a.export_this for a in self.scene_settings.animations),
        }
        inherited = {}
        if object_template:
            source = Path(self.tags_dir, utils.relative_path(object_template))
            with TagDocument(source, tags_root=self.tags_dir, game='halo1', must_exist=True) as tag:
                for field in present:
                    reference = tag.reference(tag.tag.root(), field)
                    if reference:
                        inherited[field] = reference.RelativePathWithExtension
        result = {}
        template_components = (self._model_template_components()
                               if self.asset_type.name == 'MODEL' else None)
        for field, setting, extension in (
            ('model', 'template_render_model', self.halo1_model_type),
            ('collision model', 'template_collision_model', 'model_collision_geometry'),
            ('animation graph', 'template_model_animation_graph', 'model_animations'),
            ('physics', 'template_physics_model', 'physics'),
        ):
            template = getattr(self.scene_settings, setting, '').strip()
            template_exists = bool(template and Path(
                self.tags_dir, utils.relative_path(template)).is_file())
            direct_reference = (template_components is not None
                                and not self.scene_settings.copy_referenced_tags
                                and setting.removeprefix('template_') not in template_components)
            if template_exists and direct_reference:
                result[field] = utils.relative_path(template)
            elif (present[field] or template_exists
                  or (inherited.get(field) and template_components is not None
                      and self.scene_settings.copy_referenced_tags)):
                destination = base.with_suffix('.' + extension)
                if not destination.is_file():
                    raise ExportCancelled(f'Asset component tag does not exist: {destination}')
                result[field] = utils.relative_path(destination)
            else:
                result[field] = inherited.get(field)
        return result

    def write_object_tags(self):
        """Create selected high-level object tags through blam-tags."""
        model_path = Path(self.tags_dir, self.asset_path_relative,
                          self.asset_name).with_suffix(
                              '.' + self.halo1_model_type if self.target_game == 'halo1' else '.model')
        if (self.asset_type.name == 'SKY'
                and self.target_game in {'halo1', 'halo2'}):
            self.write_classic_sky_tag(model_path)
            return
        if self.target_game != 'halo1' and not model_path.is_file():
            raise ExportCancelled(
                f'Model compilation did not create the expected tag: {model_path}')

        if self.target_game in {'halo2', 'halo3', 'halo3odst'}:
            # A local component file can be left by an earlier export or by a
            # model template. Only Blender content or an explicit component
            # template makes its reference valid for this asset.
            mesh_types = {data[0].get('bungie_mesh_type')
                          for data in self.ob_halo_data.values()}
            authored_components = {
                'render_model': bool(mesh_types.intersection({3, 11})),
                'collision_model': 2 in mesh_types,
                'model_animation_graph': any(animation.export_this
                                             for animation in self.scene_settings.animations),
                'physics_model': 12 in mesh_types,
            }
            allowed_components = {
                extension for extension, authored in authored_components.items()
                if authored or (template := getattr(
                    self.scene_settings, 'template_' + extension, '').strip())
                and Path(self.tags_dir, utils.relative_path(template)).is_file()
            }
            with ModelTag(path=model_path) as model:
                model.set_asset_paths(allowed_components=allowed_components)
                if self.asset_type.name == 'MODEL':
                    local_components = ({'render_model', 'collision_model', 'physics_model', 'model_animation_graph'}
                                        if self.scene_settings.copy_referenced_tags
                                        else self._model_template_components())
                    model.set_model_overrides(
                        self.scene_settings.template_render_model,
                        self.scene_settings.template_collision_model,
                        self.scene_settings.template_model_animation_graph,
                        self.scene_settings.template_physics_model,
                        local_components=local_components)
                if self.target_game == 'halo2':
                    model.ensure_halo2_materials()
            print(f'--- Wrote model tag paths to {model_path}')

        outputs = {'scenery'} if self.asset_type.name == 'SKY' else {
            tag_type for tag_type in self.supported_object_tag_types
            if getattr(self.scene_settings, 'output_' + tag_type, False)
        }
        if self.asset_type.name == 'MULTI_MODEL':
            outputs = {self.scene_settings.halo2_multi_model_type
                       if self.target_game == 'halo2' else 'crate'}
        model_reference = utils.relative_path(model_path)
        for tag_type in sorted(outputs):
            destination = model_path.with_suffix('.' + tag_type)
            template = getattr(self.scene_settings, 'template_' + tag_type, '')
            if template:
                template_path = Path(self.tags_dir, utils.relative_path(template))
                if not template_path.is_file():
                    utils.print_warning(
                        f'Tag template does not exist: {template_path}')
                    template = ''
                elif not destination.exists():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    utils.copy_file(template_path, destination)
                    print(f'--- Loaded {tag_type} tag template')

            with ObjectDocument(destination, tags_root=self.tags_dir,
                                game=self.target_game) as tag:
                if self.target_game == 'halo1':
                    base = model_path.with_suffix('')
                    references = self.halo1_object_references(base, template)
                    if references.get('model') and references.get('animation graph'):
                        self.validate_halo1_animation_skeleton(
                            Path(self.tags_dir, references['model']),
                            Path(self.tags_dir, references['animation graph']))
                    for field, path in references.items():
                        tag.set_reference(tag.object_struct(), field, path)
                else:
                    tag.set_model_tag_path(model_reference)
            print(f'--- Wrote {destination}')

    def structure_source_assignment(self, source: Path) -> tuple[str, bool]:
        """Recover the BSP/role encoded from Foundry's region assignment."""
        if self.target_game not in {'halo3', 'halo3odst'}:
            return source.stem, False
        matches = set()
        for region in self.scene_settings.regions_table:
            if source.stem == region.name:
                matches.add((region.name, False))
            if source.stem == region.name + '_design':
                matches.add((region.name, True))
        if len(matches) > 1:
            raise ExportCancelled(
                f'Ambiguous structure source {source.name}: BSP names collide with design output names')
        if matches:
            return matches.pop()
        # Tags Only can reuse intermediates whose BSP is no longer in the scene.
        if source.stem.endswith('_design'):
            return source.stem[:-7], True
        return source.stem, False

    def write_classic_scenario_tag(self, structure_sources: list[Path],
                                   design_sources: dict[Path, str] | None = None) -> None:
        """Create/update a classic scenario with its compiled BSP references."""
        destination = Path(
            self.tags_dir, self.asset_path_relative, self.asset_name
        ).with_suffix('.scenario')
        is_new = not destination.is_file() or getattr(self, 'setup_scenario', False)
        bsp_paths: list[Path] = []
        for source in structure_sources:
            bsp = Path(
                self.tags_dir, self.asset_path_relative, source.stem
            ).with_suffix('.scenario_structure_bsp')
            if not bsp.is_file():
                raise ExportCancelled(
                    f'Structure compilation did not create the expected tag: {bsp}')
            bsp_paths.append(Path(utils.relative_path(bsp)))

        design_paths = {}
        for source, bsp_name in (design_sources or {}).items():
            bsp = Path(self.tags_dir, self.asset_path_relative,
                       bsp_name).with_suffix('.scenario_structure_bsp')
            design = Path(self.tags_dir, self.asset_path_relative,
                          source.stem).with_suffix('.structure_design')
            for tag in (bsp, design):
                if not tag.is_file():
                    raise ExportCancelled(f'Structure compilation did not create the expected tag: {tag}')
            bsp_reference = Path(utils.relative_path(bsp))
            design_paths[bsp_reference] = Path(utils.relative_path(design))
            if bsp_reference not in bsp_paths:
                bsp_paths.append(bsp_reference)

        with ScenarioDocument(
            destination, tags_root=self.tags_dir, game=self.target_game
        ) as scenario:
            preservation = (getattr(self, 'halo1_scenario_preservation', None)
                            or getattr(self, 'halo2_scenario_preservation', None)
                            or getattr(self, 'halo3_scenario_preservation', None))
            bound = preservation is not None and preservation.bind_bsps(scenario, bsp_paths)
            if not bound:
                scenario.ensure_structure_bsps(bsp_paths)
            if (structure_sources and 'structure' in self.export_tag_types
                    and (not bound or self.target_game in {'halo1', 'halo2'})
                    and not self.limit_bsps_to_selection and not getattr(self, 'limit_perms_to_selection', False)
                    and getattr(self.export_settings, 'export_mode', None) != 'TAGS'
                    and not getattr(self.scene_settings, 'export_visible_only', False)
                    and not getattr(self.scene_settings, 'export_selected_only', False)
                    and not self.export_settings.preserve_non_asset_bsps):
                scenario.retain_structure_bsps(bsp_paths)
            if design_paths:
                scenario.set_structure_designs(design_paths)
            if (self.target_game in {'halo3', 'halo3odst'} and structure_sources
                    and not self.limit_bsps_to_selection):
                seams = destination.with_suffix('.structure_seams')
                if seams.is_file() and getattr(self, 'structure_seams_present', True):
                    scenario.set_reference(scenario.tag.root(), 'structure seams',
                                           utils.relative_path(seams))
                else:
                    previous = scenario.reference(scenario.tag.root(), 'structure seams')
                    if (previous is not None and (
                            getattr(self, 'halo3_scenario_preservation', None) is not None
                            or previous.RelativePathWithExtension.casefold() ==
                            str(utils.relative_path(seams)).replace('/', '\\').casefold())):
                        scenario.set_reference(scenario.tag.root(), 'structure seams', None)
            if is_new:
                self.setup_scenario = True
                scenario.set_scenario_type(self.scene_settings.scenario_type)
                scenario.create_default_profile()
        print(f'--- Wrote {destination}')

    def write_classic_sky_tag(self, model_path: Path) -> None:
        """Create/update the distinct H1/H2 sky tag reference layout."""
        destination = model_path.with_suffix('.sky')
        suns = [ob for ob in self.sky_lights if ob.data.type == 'SUN']
        if len(suns) > MAX_SKY_LIGHTS:
            raise ExportCancelled(
                f'Sky tags support at most {MAX_SKY_LIGHTS} sun lights; found {len(suns)}')
        light_metadata = None
        if self.target_game in {'halo1', 'halo2'}:
            template = self.scene_settings.template_sky
            seeded = bool(template and not destination.is_file())
            if seeded:
                source = Path(self.tags_dir, template)
                if not source.is_file():
                    raise ExportCancelled(f'Sky template does not exist: {source}')
                destination.parent.mkdir(parents=True, exist_ok=True)
                utils.copy_file(source, destination)
            light_metadata = ClassicSkyLights(destination, self.asset_path, self.asset_name,
                                             template, suns, seeded=seeded)
        with SkyDocument(destination, tags_root=self.tags_dir,
                         game=self.target_game) as tag:
            root = tag.tag.root()
            if self.target_game == 'halo1':
                tag.set_reference(root, 'model', utils.relative_path(model_path))
                animation = model_path.with_suffix('.model_animations')
            else:
                render_model = model_path.with_suffix('.render_model')
                if not render_model.is_file():
                    raise ExportCancelled(
                        f'Sky compilation did not create the expected tag: {render_model}')
                tag.set_reference(root, 'render model',
                                  utils.relative_path(render_model))
                if tag.tag_is_new:
                    tag.required_field(root, 'render model scale').set(1.0)
                    tag.required_field(root, 'movement scale').set(1.0)
                animation = model_path.with_suffix('.model_animation_graph')
            if animation.is_file():
                tag.set_reference(root, 'animation graph',
                                  utils.relative_path(animation))
            if suns or (light_metadata is not None and light_metadata.managed):
                rotation = Matrix.Rotation(
                    utils.blender_halo_rotation_diff(self.scene_settings.forward_direction),
                    3, 'Z')
                records = []
                for ob in suns:
                    direction = (rotation @ (ob.matrix_world.to_quaternion()
                                             @ Vector((0, 0, 1)))).normalized()
                    records.append(SkyLightRecord(
                        tuple(direction), tuple(ob.data.color), ob.data.energy))
                templates = light_metadata.templates(tag) if light_metadata is not None else None
                tag.set_sky_lights(records, templates=templates)
        if light_metadata is not None:
            light_metadata.save()
        print(f'--- Wrote {destination}')

    def write_classic_animation_events(self) -> None:
        """Apply Blender metadata after Tool creates the classic animation tag."""
        extension = ('model_animations' if self.target_game == 'halo1'
                     else 'model_animation_graph')
        destination = Path(
            self.tags_dir, self.asset_path_relative, self.asset_name
        ).with_suffix('.' + extension)
        if not destination.is_file():
            raise ExportCancelled(
                f'Animation compilation did not create the expected tag: {destination}')
        # Single clips keep events on scene settings, but their timeline lives
        # on the owning Blender scene rather than an animation-list entry.
        animations = {
            animation.name: (SimpleNamespace(
                animation_events=animation.anim.animation_events,
                frame_start=animation.anim.id_data.frame_start,
            ) if self.asset_type.name == 'SINGLE_ANIMATION' else animation.anim)
            for animation in self.virtual_scene.animations
            if (hasattr(animation, 'legacy_tracks')
                or bool(animation.anim.animation_events))
            and animation.name not in self.skipped_legacy_animations
        }
        settings = (tuple(animation for animation in self.anims_for_tag_info
                          if animation.name not in self.skipped_legacy_animations)
                    if self.target_game == 'halo1' else ())
        world_animations = (self.reach_world_animations
                            if self.target_game == 'halo1' else ())
        write_screens = self.scene_settings.blend_screens_from_blender
        if not animations and not settings and not world_animations and not write_screens:
            return
        with AnimationGraphTag(destination) as graph:
            count = (graph.inline_events_from_blender(animations)
                     if animations else 0)
            if settings:
                graph.set_animation_settings(settings)
            if world_animations:
                graph.set_world_animations(world_animations)
            if write_screens:
                try:
                    screen_count = graph.blend_screens_from_blender(
                        self.scene_settings.blend_screens,
                        self.scene_settings.animations,
                    )
                except ValueError as exc:
                    raise ExportCancelled(str(exc)) from exc
        if animations:
            print(f'--- Updated frame events for {count} animation(s) in {destination}')
        if settings:
            print(f'--- Updated animation settings for {len(settings)} animation(s) in {destination}')
        if world_animations:
            print(f'--- Updated {len(world_animations)} world-relative animation(s) in {destination}')
        if write_screens:
            print(f'--- Wrote {screen_count} blend screen(s) in {destination}')

    def create_event_objects(self, animation):
        unsupported = [
            event.event_type for event in animation.animation_events
            if event.event_type != '_connected_geometry_animation_event_type_frame'
        ]
        if unsupported:
            raise ExportCancelled(
                f'{animation.name}: classic animation tags cannot store event types: '
                + ', '.join(sorted(set(unsupported))))
        # JMA has no event channel. Frame events are written into the compiled
        # tag after Tool finishes, using the original Blender animation data.
        return [], []

    def legacy_shader_name(self, mat):
        source_name = getattr(mat, 'legacy_shader_name', '') or mat.name
        path = mat.shader_path
        if self.target_game == 'halo1':
            if self.supports_bsp and is_halo1_bsp_special_material(source_name):
                return source_name
            if not path or not path.strip() or path == 'override':
                return self.shader_collections.material_name(INVALID_SHADER_PATH)
        if not path or not path.strip() or path == 'override':
            return source_name
        # VirtualMaterial stores the tag class separately from its path.
        # Restore it before resolving the material name and validating the tag.
        shader_type = getattr(mat, 'shader_type', '')
        if shader_type.startswith('shader'):
            path = f'{path}.{shader_type}'
        if self.target_game == 'halo1' and Path(path) == LEGACY_INVALID_SHADER_PATH:
            return self.shader_collections.material_name(INVALID_SHADER_PATH)
        if (self.target_game == 'halo2' and self.asset_type.name == 'DECORATOR_SET'
                and Path(path) == H2_DECORATOR_DEFAULT_SHADER):
            ensure_halo2_decorator_shader(self.tags_dir)
            # The decorator model importer looks up a shader basename, not
            # the structure importer's shader-collection/material pair.
            return H2_DECORATOR_DEFAULT_SHADER.stem
        if path in self.shader_name_cache:
            return self.shader_name_cache[path]
        try:
            lookup_path = (self.halo3_shader_paths.resolve(path)
                           if self.target_game in {'halo3', 'halo3odst'}
                           and self.asset_type.name in {'SCENARIO', 'MODEL', 'SKY', 'MULTI_MODEL'}
                           else path)
            name = self.shader_collections.material_name(lookup_path)
        except ValueError as exc:
            if path not in self.warned_shader_paths:
                self.warnings.append(f'{mat.name}: {exc}. Using ' + ('invalid shader' if self.target_game == 'halo1' else 'material name'))
                self.warned_shader_paths.add(path)
            return (self.shader_collections.material_name(INVALID_SHADER_PATH)
                    if self.target_game == 'halo1' else source_name)
        if self.target_game == 'halo1':
            try:
                filename(name)
            except ValueError:
                if path not in self.warned_shader_paths:
                    self.warnings.append(f'{mat.name}: invalid Halo 1 shader path {path}. Using invalid shader')
                    self.warned_shader_paths.add(path)
                return self.shader_collections.material_name(INVALID_SHADER_PATH)
        source = Path(self.tags_dir, utils.relative_path(path))
        if self.target_game == 'halo2' and not source.suffix:
            source = source.with_suffix('.shader')
        extension = source.suffix.lower()
        invalid_source = (not source.is_file()
                          or not source.resolve().is_relative_to(Path(self.tags_dir).resolve())
                          or not extension.startswith('.shader')
                          or (self.target_game == 'halo1' and extension not in HALO1_EMISSIVE_SHADER_EXTENSIONS))
        if invalid_source and path not in self.warned_shader_paths:
            self.warnings.append(f'{mat.name}: shader path is invalid or missing: {path}')
            self.warned_shader_paths.add(path)
        if self.target_game == 'halo1':
            if invalid_source:
                return self.shader_collections.material_name(INVALID_SHADER_PATH)
            self.halo1_shader_paths[name.casefold()] = source.resolve().relative_to(Path(self.tags_dir).resolve())
        self.shader_name_cache[path] = name
        return name

    def parent_index(self, node, implied_root=False):
        if node.mesh is not None and len(node.mesh.bone_bindings) == 1 and node.mesh.bone_bindings[0] in self.bone_index:
            return self.bone_index[node.mesh.bone_bindings[0]]
        ob = node.ob
        while ob is not None:
            if ob.parent_type == 'BONE' and ob.parent is not None and ob.parent.type == 'ARMATURE':
                from ..legacy.biped_controller import exported_parent
                parent = exported_parent(ob.parent, ob.parent_bone, self.bone_index)
                if parent is not None:
                    return self.bone_index[parent]
            ob = ob.parent
        return 0 if self.bones or implied_root else -1

    def face_materials(self, node, asset, cache):
        mesh = node.mesh
        for_editing = getattr(self.virtual_scene, 'for_editing', False)
        materials = {}
        regions = {v: k for k, v in self.virtual_scene.regions.items()}
        globals_ = {v: k for k, v in self.virtual_scene.global_materials.items()}
        overrides = tuple((key, face_set.array) for key, face_set in mesh.face_properties.items())
        ass_version = asset.version if isinstance(asset, ass.ASS) else None
        permutation = node.permutation or 'default'
        lod = (node.ob.nwo.mesh_lod
               if self.target_game == 'halo2' and node.tag_type == 'render'
               else '')

        def resolve(face, shader):
            props = dict(node.props)
            for key, array in overrides:
                value = array[face]
                props[key] = value.tolist() if hasattr(value, 'tolist') else value
            instance_face_mode = props.get('foundry_halo1_instance_face_mode')
            if instance_face_mode is not None:
                props['bungie_face_mode'] = instance_face_mode
            if props.get('foundry_halo1_proxy_geometry') == 'collision':
                # A two-sided collision surface does not carve a solid region
                # out of the render BSP. Keep the original structure visible.
                props['bungie_face_sides'] = FaceSides.two_sided.value
            if ass_version is not None and props.get('bungie_mesh_type') == 13:
                shader = getattr(self, 'portal_material_names', {}).get(id(node), {}).get(shader, shader)
            region = props.get('bungie_face_region', node.region or 'default')
            if not isinstance(region, str):
                region = regions[region]
            gm = props.get('bungie_face_global_material', props.get('bungie_mesh_global_material', 'default'))
            if not isinstance(gm, str):
                gm = globals_[gm]
            if self.supports_bsp:
                gm = 'default'  # Pre-H4 BSP surface types are resolved from shaders.
                if self.target_game in {'halo3', 'halo3odst'}:
                    # Material-authored seams keep their name; Foundry seam
                    # objects (including reversed copies) use their own BSP.
                    if shader.casefold().startswith('+seam:'):
                        props['bungie_mesh_type'] = 14
                    if props.get('bungie_mesh_type') == 14:
                        props.setdefault('bungie_mesh_seam_associated_bsp', node.region or 'default')
            if self.target_game == 'halo1' and props.get('bungie_mesh_type') == 13:
                if node.ob.nwo.is_property_set('portal_exact'):
                    props['foundry_portal_exact'] = node.ob.nwo.portal_exact
            halo1_model = self.target_game == 'halo1' and not self.supports_bsp
            if halo1_model and node.tag_type == 'render' and props.get('bungie_face_sides') in {2, 3, 4, 5, 6, 7}:
                self.halo1_two_sided_shaders.add(shader.casefold())
            if (ass_version is None and self.target_game in {'halo3', 'halo3odst'}
                    and jms_emissive_unsupported(props)):
                warning = f'{node.name}: JMS can store emissive power, but full colour, focus, attenuation and frustum settings require ASS'
                if warning not in self.warnings:
                    self.warnings.append(warning)
            name, lighting = material_variant(shader, props, gm, ass_version, self.target_game,
                                             model=halo1_model)
            if node.tag_type == 'collision':
                # Surface-type names still carry collision sidedness flags.
                # Dropping % loses the opposite side of sheet collision.
                name, _ = material_variant(gm, props, 'default', None, self.target_game)
            elif node.tag_type == 'physics':
                name = gm
            # H2 Tool expects LOD before permutation/region, after an optional
            # Max sub-material ID. An end-of-line LOD is not equivalent.
            definition = (f'{lod} ' if lod else '') + f'{permutation} {region}'
            if self.target_game == 'halo1':
                # H1 stores the optional texture filename here. Regions are
                # triangle records and permutations/LODs are JMS filenames.
                definition = '<none>'
            key = (name, definition, lighting)
            if for_editing:
                # A file may collapse distinct materials using the same shader.
                key += (mat, permutation, mesh.uv_names, mesh.color_names)
            if key not in cache:
                cache[key] = len(asset.materials)
                if for_editing:
                    asset.materials.append(_EditableMaterial(
                        name, definition, region, permutation, blender_material=mat.blender_material,
                        uv_names=mesh.uv_names, color_names=mesh.color_names))
                else:
                    asset.materials.append(ass.Material(name, definition, lighting) if ass_version is not None
                                           else jms.Material(name, definition, region, permutation, lod.lower()))
            return cache[key], region

        for mat, _, (start, count) in mesh.groups:
            faces = range(int(start), int(start + count))
            if not faces:
                continue
            # Portal materials identify partition groups, never shader tags.
            if self.target_game in ASS_GAMES and node.props.get('bungie_mesh_type') == 13:
                shader = getattr(mat, 'legacy_shader_name', '') or mat.name
            else:
                shader = self.legacy_shader_name(mat)
            if self.target_game == 'halo1' and self.supports_bsp:
                source_name = getattr(mat, 'legacy_shader_name', '') or mat.name
                if source_name.startswith('+') and shader != source_name:
                    shader += source_name[len(source_name.rstrip(HALO1_BSP_FLAGS)):]
            if not overrides:
                materials.update(dict.fromkeys(faces, resolve(faces.start, shader)))
                continue
            # Cache complete override combinations within each material group.
            # Raw array bytes retain integer precision and vector components.
            variants = {}
            if len(faces) >= 32 and all(getattr(array, 'dtype', None) is not None
                                       and array.dtype.kind in 'biufc' for _, array in overrides):
                import numpy as np
                # Group raw bytes rather than coercing mixed attributes to
                # floats. Retain first-use order across bounded batches, since
                # material order affects Tool's processing of geometry.
                for batch_start in range(faces.start, faces.stop, 65536):
                    foundry_output._raise_if_cancel_requested()
                    batch_end = min(batch_start + 65536, faces.stop)
                    count = batch_end - batch_start
                    rows = np.concatenate([
                        np.ascontiguousarray(array[batch_start:batch_end]).view(np.uint8).reshape(count, -1)
                        for _, array in overrides], axis=1)
                    keys = rows.view(np.dtype((np.void, rows.shape[1]))).ravel()
                    _, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
                    resolved = [None] * len(first)
                    for index in np.argsort(first):
                        signature = keys[first[index]].tobytes()
                        if signature not in variants:
                            variants[signature] = resolve(batch_start + int(first[index]), shader)
                        resolved[index] = variants[signature]
                    materials.update(zip(range(batch_start, batch_end),
                                         (resolved[index] for index in inverse.tolist())))
                continue
            for face in faces:
                signature = tuple(array[face].tobytes() for _, array in overrides)
                if signature not in variants:
                    variants[signature] = resolve(face, shader)
                materials[face] = variants[signature]
        # VirtualMesh assigns the invalid material to empty slots. Keep its
        # resolved index and face properties: Tool rejects -1 on triangles.
        return materials

    def vertices(self, node, matrix, weighted=True, implied_root=False, *, ass_uvs=False, unit_scale=None, flip_v=False):
        mesh = node.mesh
        normal_matrix = matrix.to_3x3().inverted().transposed()
        position_rows = tuple(tuple(row) for row in matrix)[:3]
        unit_scale = self.to_halo_scale if unit_scale is None else unit_scale
        vertices = []
        skinned = weighted and mesh.bone_weights is not None
        palette = tuple(self.bone_index.get(name) for name in mesh.bone_bindings) if skinned else ()
        rigid_influences = ((self.parent_index(node, implied_root), 1),) if (
            weighted and not skinned and (self.bones or implied_root)) else ()
        # Convert array rows in bounded batches, avoiding NumPy scalar iteration
        # without retaining a second full Python copy of the mesh attributes.
        for start in range(0, len(mesh.positions), 1024):
            foundry_output._raise_if_cancel_requested()
            end = start + 1024
            positions = mesh.positions[start:end].tolist()
            normals = mesh.normals[start:end].tolist() if mesh.normals is not None else [(0, 0, 1)] * len(positions)
            colors = mesh.vertex_colors[0][start:end].tolist() if mesh.vertex_colors else None
            uv_layers = [uv[start:end, :3 if ass_uvs else 2].tolist() for uv in mesh.texcoords]
            if flip_v:
                # H2 ASS stores tag-space V directly, unlike JMS. Convert only
                # at this boundary, in Python float precision, without changing
                # Blender's editable UVs or the shared virtual mesh arrays.
                for layer in uv_layers:
                    for uv in layer:
                        uv[1] = 1.0 - uv[1]
            indices = mesh.bone_indices[start:end].tolist() if skinned else None
            weights = mesh.bone_weights[start:end].tolist() if skinned else None
            for i, position in enumerate(positions):
                influences = rigid_influences
                if skinned:
                    influences = []
                    for index, weight in zip(indices[i], weights[i]):
                        if weight:
                            bone = palette[int(index)]
                            if bone is None:
                                name = mesh.bone_bindings[int(index)]
                                raise ExportCancelled(f'{node.name}: unknown skin bone {name}')
                            influences.append((bone, weight))
                    total = sum(w for _, w in influences)
                    # JMS must keep the prepared float32 values. Normalizing
                    # their slightly non-unit double sum moves half-step weights
                    # across Tool's rounding boundary. ASS retains its policy.
                    if (self.target_game in {'halo3', 'halo3odst'} and not ass_uvs
                            and abs(total - 1.0) <= 1e-6):
                        influences = tuple(influences)
                    else:
                        influences = tuple((b, w / total) for b, w in influences)
                normal = normal_matrix @ Vector(normals[i])
                # Authored unit normals need not be normalized a second time
                # in float32. Preserve their precision at rigid transforms.
                if abs(normal.length_squared - 1.0) > 1e-5:
                    normal.normalize()
                texcoords = tuple(tuple(uv[i]) for uv in uv_layers)
                # Keep conversion arithmetic in double precision until Tool
                # reads the text. A float32 scale/unscale pair moves shared
                # structure vertices by an extra ulp and creates thin slivers.
                output_position = tuple((sum(row[c] * position[c] for c in range(3)) + row[3])
                                        * unit_scale for row in position_rows)
                vertices.append(jms.Vertex(output_position, tuple(normal),
                    influences, texcoords, tuple(colors[i]) if colors is not None else None))
        return vertices

    def xref_record(self, node) -> tuple[str, str, int]:
        """Return the legacy XREF path, object name and signed identifier."""
        tag_path = str(node.props.get('bungie_marker_game_instance_tag_name', '') or
                       node.ob.nwo.marker_game_instance_tag_name or '')
        if not tag_path:
            raise ExportCancelled(f'{node.name}: tag-reference path is missing')
        relative = Path(tag_path.replace('\\', '/'))
        if relative.is_absolute():
            try:
                relative = relative.relative_to(self.tags_dir)
            except ValueError:
                raise ExportCancelled(
                    f'{node.name}: tag-reference path is outside this project: {tag_path}') from None
        elif relative.parts and relative.parts[0].casefold() == 'tags':
            relative = Path(*relative.parts[1:])
        name = relative.stem
        asset_dir = relative.parent
        if asset_dir.name.casefold() != name.casefold():
            asset_dir /= name
        # Tool resolves the current tag reference from a source-model path.
        path = str(Path(self.data_dir, asset_dir, 'render', name + '.max'))
        identity = str(node.props.get('bungie_object_ID', '') or f'{node.name}\0{tag_path}')
        return path, name, utils.id_from_string(identity)

    def marker_group_name(self, node):
        """Use the shared tag group, rather than Blender's unique object name."""
        return node.props.get('bungie_marker_model_group', node.name)

    def marker_permutations(self, node, name, available=None):
        """Resolve a marker's include/exclude scope within this output."""
        nwo = node.ob.nwo
        if not nwo.marker_uses_regions:
            return (name,)
        permutations = {name} if available is None else set(available)
        listed = {p.name for p in nwo.marker_permutations}
        if listed:
            permutations = (permutations - listed if nwo.marker_permutation_type == 'exclude'
                            else permutations & listed)
        return sorted(permutations)

    def jms_asset(self, name, nodes, markers, folder, *, include_physics=False, filter_markers=True,
                  marker_materials=()):
        asset = jms.JMS(name=name, version=self.jms_version,
                        preserve_normalized_weights=self.target_game in {'halo3', 'halo3odst'})
        # Tool needs a material to parse a marker-only file, and one for each
        # scoped region/permutation. Reduce to the required scopes below.
        asset.materials.extend(marker_materials[:1])
        marker_scopes = set()
        if (self.target_game in {'halo3', 'halo3odst'}
                and self.asset_type.name == 'SKY' and folder == 'render'):
            rotation = Matrix.Rotation(self.rotation_correction, 3, 'Z')
            # Match Foundry's sky import/generator convention: +Z points at
            # the light, color stores radiance and energy stores solid angle.
            # Keep the same stable order (and final sun) as _setup_skylights.
            for ob in sorted(self.sky_lights, key=utils.skylight_sort_key):
                if ob.data.type != 'SUN':
                    continue
                direction = (rotation @ (ob.matrix_world.to_quaternion()
                                         @ Vector((0, 0, 1)))).normalized()
                asset.skylights.append((tuple(direction), tuple(ob.data.color),
                                        ob.data.energy))
        if self.bones:
            for bone in self.bones:
                parent = self.bone_parents[bone.name]
                matrix = bone.matrix_world
                if asset.version < 8205 and parent != -1:
                    matrix = self.bones[parent].matrix_world.inverted() @ matrix
                asset.nodes.append(jms.Node(bone.name, parent, transform(matrix, self.to_halo_scale, asset.version < 8205)))
        else:
            asset.nodes.append(jms.Node(
                'implied_root_node', -1,
                jms.Transform((0, 0, 0, 1), (0, 0, 0))))
        asset.checksum = self.legacy_node_checksum(asset.nodes)
        source = getattr(self, 'halo1_skeleton', None)
        if source is not None:
            asset.nodes = source.apply(asset.nodes)
            asset.preserve_node_hierarchy = True
        cache = {}
        portal_groups = []
        halo1_instances = []
        halo1_imported_collision = False
        halo1_proxy_faces = {}
        for node in nodes:
            foundry_output._raise_if_cancel_requested()
            if self.target_game == 'halo1' and node.tag_type == 'physics':
                # H1 Tool builds mass points from JMS markers, not triangles.
                # Collision meshes share this folder and still need geometry.
                if node.props.get('bungie_mesh_primitive_type') != '_connected_geometry_primitive_type_sphere':
                    raise ExportCancelled(f'{node.name}: Halo 1 physics mass points must be spheres')
                parent = self.parent_index(node, implied_root=True)
                matrix = node.matrix_world
                if parent != -1 and self.bones:
                    matrix = self.bones[parent].matrix_world.inverted() @ matrix
                if not asset.regions:
                    # Tool requires a region even for a marker-only physics JMS.
                    asset.regions.append('default')
                asset.markers.append(jms.Marker(
                    node.name.lstrip('$'), -1, parent,
                    transform(matrix, self.to_halo_scale),
                    float(node.props['bungie_mesh_primitive_sphere_radius'])))
                continue
            materials = self.face_materials(node, asset, cache)
            if (folder == 'physics' or (include_physics and node.tag_type == 'physics')) and self.jms_version >= 8206:
                if len({m[0] for m in materials.values()}) > 1:
                    raise ExportCancelled(f'{node.name}: split physics shapes with different collision materials into separate objects')
                parent = self.parent_index(node, implied_root=True)
                matrix = node.matrix_world
                if parent != -1 and self.bones:
                    matrix = self.bones[parent].matrix_world.inverted() @ matrix
                material = next(iter(materials.values()), (-1, 'default'))[0]
                primitive = node.props.get(
                    'bungie_mesh_primitive_type',
                    '_connected_geometry_primitive_type_none')
                dimensions = ()
                kind = 'convex'
                if primitive == '_connected_geometry_primitive_type_sphere':
                    kind = 'sphere'
                    dimensions = (float(node.props['bungie_mesh_primitive_sphere_radius']),)
                elif primitive == '_connected_geometry_primitive_type_box':
                    kind = 'box'
                    dimensions = tuple(float(node.props[name]) for name in (
                        'bungie_mesh_primitive_box_width',
                        'bungie_mesh_primitive_box_length',
                        'bungie_mesh_primitive_box_height'))
                elif primitive == '_connected_geometry_primitive_type_pill':
                    kind = 'pill'
                    radius = float(node.props['bungie_mesh_primitive_pill_radius'])
                    total_height = float(node.props['bungie_mesh_primitive_pill_height'])
                    dimensions = (max(0.0, total_height - radius * 2.0), radius)
                if kind != 'convex':
                    valid_dimensions = (dimensions[-1] > 0.0 if kind == 'pill'
                                        else bool(dimensions) and all(
                                            value > 0.0 for value in dimensions))
                    if not valid_dimensions:
                        raise ExportCancelled(
                            f'{node.name}: {kind} physics dimensions must be positive')
                    shape_transform = transform(matrix, self.to_halo_scale)
                    asset.shapes.append(jms.Shape(
                        kind, node.name.lstrip('$'), parent, material,
                        shape_transform, dimensions=dimensions))
                else:
                    # Convex records can represent arbitrary evaluated physics meshes.
                    points = tuple(v.position for v in self.vertices(node, matrix, False))
                    asset.shapes.append(jms.Shape('convex', node.name, parent, material,
                        jms.Transform((0, 0, 0, 1), (0, 0, 0)), vertices=points))
                continue
            vertices = self.vertices(node, node.matrix_world, implied_root=True)
            ordered_corners = self.target_game in {'halo3', 'halo3odst'} and folder == 'render'
            offset = len(asset.vertices)
            if not ordered_corners:
                asset.vertices.extend(vertices)
            triangles = node.mesh.indices.reshape((-1, 3))
            face_order = getattr(node.mesh, 'legacy_face_order', None) if ordered_corners else None
            first_triangle = len(asset.triangles)
            for face in range(len(triangles)) if face_order is None else face_order:
                triangle = triangles[face]
                material, region = materials[face]
                if region not in asset.regions:
                    asset.regions.append(region)
                indices = tuple(int(i) for i in triangle)
                if node.negative_scaling:
                    indices = indices[0], indices[2], indices[1]
                if ordered_corners:
                    # Tool's welding depends on both polygon order and separate
                    # triangle corners. Sharing identical input vertices changes
                    # which nearby UV values survive. Keep Blender's mesh intact.
                    offset = len(asset.vertices)
                    # Mirror operations mutate records: corners must own their
                    # records even when they reference the same prepared vertex.
                    asset.vertices.extend(copy(vertices[i]) for i in indices)
                    indices = (offset, offset + 1, offset + 2)
                else:
                    indices = tuple(i + offset for i in indices)
                asset.triangles.append(jms.Triangle(material, indices, asset.regions.index(region)))
            if self.target_game == 'halo1' and folder == 'structure':
                faces = range(first_triangle, len(asset.triangles))
                halo1_imported_collision |= bool(node.ob.data.get('foundry_halo2_bsp_import'))
                proxy_geometry = node.props.get('foundry_halo1_proxy_geometry')
                if proxy_geometry:
                    halo1_proxy_faces.update(dict.fromkeys(faces, proxy_geometry == 'collision'))
                elif node.props.get('foundry_halo1_instance'):
                    halo1_instances.append((node.name, faces))
                portal_groups.append(faces)
        if (folder == 'physics' or include_physics) and self.jms_version >= 8206:
            for node in markers:
                marker_type = node.props.get('bungie_marker_type')
                if marker_type not in {
                        '_connected_geometry_marker_type_physics_hinge_constraint',
                        '_connected_geometry_marker_type_physics_socket_constraint'}:
                    continue
                parent_name = node.props.get('bungie_physics_constraint_parent', '')
                child_name = node.props.get('bungie_physics_constraint_child', '')
                parent = self.bone_index.get(parent_name, -1)
                external = node.ob.nwo.physics_constraint_child_is_world
                child = -1 if external else self.bone_index.get(child_name, -1)
                if parent < 0 or (child < 0 and not external):
                    raise ExportCancelled(
                        f'{node.name}: physics constraint endpoints must name '
                        'bones in the exported skeleton')
                parent_matrix = self.bones[parent].matrix_world.inverted() @ node.matrix_world
                child_world = node.matrix_world
                frame = node.ob.nwo.physics_constraint_child_frame
                if (external or self.target_game in {'halo3', 'halo3odst'}) and frame is not None:
                    if frame not in self.context.scene.objects.values():
                        raise ExportCancelled(f'{node.name}: child joint frame is not in the exported scene')
                    evaluated = frame.evaluated_get(self.virtual_scene.depsgraph)
                    if self.is_model and self.main_armature is not None:
                        from ..legacy.biped_controller import model_matrix
                        child_world = self.virtual_scene.rotation_matrix @ model_matrix(frame, self.main_armature)
                    else:
                        child_world = self.virtual_scene.rotation_matrix @ evaluated.matrix_world
                child_matrix = child_world if external else self.bones[child].matrix_world.inverted() @ child_world
                use_limits = bool(node.props.get(
                    'bungie_physics_constraint_use_limits', 0))
                if marker_type.endswith('hinge_constraint'):
                    kind = 'hinge'
                    limits = (
                        int(use_limits), 0.0,
                        float(node.props.get('bungie_physics_constraint_hinge_min', 0.0)),
                        float(node.props.get('bungie_physics_constraint_hinge_max', 0.0)),
                    )
                elif not use_limits and self.jms_version >= 8210:
                    # Type 0 is a ball and socket. Its three angular ranges are unused.
                    kind = 'point_to_point'
                    limits = (0, -45., 45., -45., 45., -45., 45., 0.)
                else:
                    kind = 'ragdoll'
                    limits = (
                        float(node.props.get('bungie_physics_constraint_twist_start', 0.0)),
                        float(node.props.get('bungie_physics_constraint_twist_end', 0.0)),
                        float(node.props.get('bungie_physics_constraint_cone_min', 0.0)),
                        float(node.props.get('bungie_physics_constraint_cone_angle', 0.0)),
                        float(node.props.get('bungie_physics_constraint_plane_min', 0.0)),
                        float(node.props.get('bungie_physics_constraint_plane_max', 0.0)),
                    ) if use_limits else (0.0,) * 6
                    if self.jms_version >= 8213:
                        limits += (0.0,)
                asset.constraints.append(jms.Constraint(
                    kind, node.name.lstrip('$'), parent, child,
                    transform(parent_matrix, self.to_halo_scale),
                    transform(child_matrix, self.to_halo_scale), limits))
        # Structure markers belong to their BSP and are part of structure
        # export; model marker options and permutation scopes do not apply.
        structure_markers = folder == 'structure'
        if structure_markers or ((folder in {'render', 'models', 'collision'} or include_physics)
                                 and 'markers' in self.export_tag_types):
            xref_indices = {}
            merged_render = folder == 'render' and self.target_game in {'halo3', 'halo3odst'}
            region_permutations = defaultdict(set)
            for material in (*asset.materials, *marker_materials):
                region_permutations[material.region].add(material.permutation)
            for node in markers:
                if structure_markers and node.region != asset.name:
                    continue
                nwo = node.ob.nwo
                collision_marker = nwo.marker_type == '_connected_geometry_marker_type_pathfinding_sphere'
                physics_marker = nwo.marker_type == '_connected_geometry_marker_type_physics_constraint'
                if ((folder == 'collision' and not collision_marker) or
                        (folder != 'collision' and (collision_marker or physics_marker))):
                    continue
                scoped_permutations = (name,)
                if not structure_markers and (filter_markers or self.jms_version >= 8205):
                    available = (self.permutations if not filter_markers else
                                 region_permutations[node.region or 'default'] if merged_render else None)
                    scoped_permutations = self.marker_permutations(node, name, available)
                    if not scoped_permutations:
                        continue
                if nwo.marker_type == '_connected_geometry_marker_type_game_instance':
                    try:
                        path, xref_name, identifier = self.xref_record(node)
                    except ValueError as exc:
                        self.warnings.append(f'{exc}. Skipping marker')
                        continue
                    key = path.casefold(), xref_name.casefold()
                    xref_index = xref_indices.get(key)
                    if xref_index is None:
                        xref_index = len(asset.xrefs)
                        xref_indices[key] = xref_index
                        asset.xrefs.append((path, xref_name))
                    asset.instances.append((node.name, identifier, xref_index,
                                            transform(node.matrix_world, self.to_halo_scale)))
                    continue
                parent = self.parent_index(node, implied_root=True)
                matrix = node.matrix_world
                if parent != -1 and self.bones:
                    matrix = self.bones[parent].matrix_world.inverted() @ matrix
                region = node.region or 'default'
                uses_regions = nwo.marker_uses_regions and not structure_markers
                if not structure_markers and region not in asset.regions:
                    asset.regions.append(region)
                group_name = self.marker_group_name(node)
                radius = node.props.get('bungie_mesh_primitive_sphere_radius', 1)
                if (self.target_game in {'halo3', 'halo3odst'} and not structure_markers
                        and nwo.marker_type in {
                            '_connected_geometry_marker_type_model',
                            '_connected_geometry_marker_type_effects',
                            '_connected_geometry_marker_type_garbage',
                            '_connected_geometry_marker_type_hint',
                            '_connected_geometry_marker_type_target'}):
                    # Render-marker scale is dimensionless, unlike collision
                    # pathfinding spheres. Tool converts JMS radius / 100.
                    radius = nwo.marker_scale * max(abs(v) for v in matrix.to_scale()) * 100
                for permutation in scoped_permutations:
                    marker_name = f'({permutation} {region}){group_name}' if uses_regions and self.jms_version >= 8205 else group_name
                    if uses_regions:
                        marker_scopes.add((region, permutation))
                    asset.markers.append(jms.Marker(marker_name, asset.regions.index(region) if uses_regions else -1,
                        parent, transform(matrix, self.to_halo_scale), radius))
        if marker_materials and marker_scopes:
            scoped_materials = {}
            for material in marker_materials:
                key = material.region, material.permutation
                if key in marker_scopes:
                    scoped_materials.setdefault(key, material)
            asset.materials = list(scoped_materials.values()) or asset.materials
        if self.target_game == 'halo1' and folder == 'physics' and asset.markers and not asset.materials:
            # Tool also requires a material to build its intermediate model,
            # even though mass points do not reference any faces or shaders.
            asset.materials.append(jms.Material('default', '<none>'))
        if self.asset_type.name in {'PARTICLE_MODEL', 'DECORATOR_SET'}:
            asset_label = self.asset_type.name.lower().replace('_', '-')
            vertex_bones = []
            for vertex in asset.vertices:
                influences = [bone for bone, weight in vertex.influences
                              if bone >= 0 and weight > 0.0]
                if len(influences) != 1:
                    raise ExportCancelled(
                        f'{asset_label} geometry must be rigid; each vertex '
                        'must have exactly one bone influence')
                vertex_bones.append(influences[0])
            section_bones = defaultdict(set)
            for triangle in asset.triangles:
                section_bones[(triangle.region, triangle.material)].update(
                    vertex_bones[index] for index in triangle.vertices)
            if any(len(bones) != 1 for bones in section_bones.values()):
                raise ExportCancelled(
                    f'{asset_label} geometry must be rigid; each material '
                    'section must use one bone')
        if self.target_game == 'halo1' and folder == 'structure':
            from ..legacy.halo1_instance_geometry import (
                bake_instances,
                log_export_fixup,
                repair_halo1_planar_slivers,
                repair_halo1_touching_edges,
            )
            from ..legacy.portal_geometry import planarize_halo1_portals
            from ..legacy.structure_geometry import stabilize_halo1_collision_slivers
            input_triangles = len(asset.triangles)
            print(f'\n--- Export Fixup [BSP {name}] ({len(halo1_instances):,} instance placements, '
                  f'{input_triangles:,} input triangles)', flush=True)
            planarize_halo1_portals(asset, portal_groups=portal_groups)
            repaired = stabilize_halo1_collision_slivers(asset)
            if repaired:
                log_export_fixup(f'Stabilized {repaired} thin sky collision surface(s)')
            detached_faces = set(halo1_proxy_faces)
            detached_faces.update(i for _, faces in halo1_instances for i in faces)
            rebuilt = repair_halo1_planar_slivers(asset.triangles, asset.vertices, asset.materials, exclude=detached_faces)
            if rebuilt:
                log_export_fixup(f'Retriangulated {rebuilt} thin structure collision patches')
            contacts = repair_halo1_touching_edges(asset.triangles, asset.vertices, asset.materials, exclude=detached_faces)
            if contacts:
                log_export_fixup(f'Subdivided {contacts} edge-only structure collision contacts')
            bake_failed = False
            if halo1_instances or halo1_proxy_faces or halo1_imported_collision:
                try:
                    bake_instances(asset, halo1_instances, self.context, proxy_faces=halo1_proxy_faces,
                                   imported_collision=halo1_imported_collision,
                                   cut_mode=self.export_settings.halo1_instance_cut_mode)
                except ExportCancelled as error:
                    if self.virtual_scene.for_editing:
                        raise  # Never replace editable meshes with the unbaked fallback.
                    # The bake only updates the JMS on success. Let Tool diagnose the original geometry.
                    bake_failed = True
                    self.warnings.append(f'{error}. Exporting BSP geometry without baking instances')
            bake_status = ' (instance bake failed)' if bake_failed else ''
            print(f'\r  - BSP [{name}] processed {input_triangles:,} triangles, '
                  f'{len(asset.triangles):,} output triangles{bake_status}', flush=True)
        return asset

    def ass_asset(self, name, nodes, markers=(), lights=(), lightmap_regions=(), *, filter_region=True,
                  filter_markers=True, decorator=False):
        if self.target_game in ASS_GAMES:
            for marker in markers:
                if marker.ob.nwo.marker_type == '_connected_geometry_marker_type_game_instance':
                    path = marker.ob.nwo.marker_game_instance_tag_name
                    supported = ass_game_object_extensions(self.target_game)
                    if Path(path).suffix.casefold() not in supported:
                        kinds = ', '.join(extension[1:] for extension in supported)
                        raise ExportCancelled(f'{marker.name}: ASS game objects support only {kinds} tags; got {path!r}')
        environment_ids = {}
        if self.target_game in {'halo3', 'halo3odst'} and self.supports_bsp:
            from ..environment_object_ids import allocate
            environment_ids = allocate(marker.ob.ob for marker in markers
                if marker.ob.nwo.marker_type == '_connected_geometry_marker_type_game_instance'
                and (not filter_region or marker.region == name))
        asset = ass.ASS(name=name, version=self.ass_version)
        cache, geometries = {}, {}
        node_instances = {}
        precision_instances = []
        from ..legacy.ass_hierarchy import AssHierarchy
        hierarchy = AssHierarchy(asset, self.virtual_scene.depsgraph, self.to_halo_scale, self.rotation_correction) if self.supports_bsp else None
        hierarchy_nodes = {}
        asset.instances.append(ass.Instance(-1, 'frame', -1, -1, 0, ass.Transform(), ass.Transform()))
        if decorator:
            asset.instances[0].name = 'Scene Root'
            asset.instances.append(ass.Instance(-1, 'b_node', 1, 0, 0, ass.Transform(), ass.Transform()))
        for bone in self.bones:
            parent = self.bone_parents[bone.name]
            matrix = bone.matrix_world
            if parent != -1:
                matrix = self.bones[parent].matrix_world.inverted() @ matrix
            value = transform(matrix, self.to_halo_scale)
            asset.instances.append(ass.Instance(-1, bone.name, len(asset.instances), parent + 1,
                0, ass.Transform(value.rotation, value.translation), ass.Transform()))
        # Proxy meshes refer to their render instance by parent index, so emit
        # ordinary nodes first even if the virtual-scene dictionary order was
        # changed by evaluation.
        ordered_nodes = sorted(nodes, key=lambda node: node.proxy_parent is not None)
        from ..legacy.portal_groups import allocate_portal_materials
        self.portal_material_names = allocate_portal_materials(
            (id(node), node.props.get('foundry_portal_group_index', -1),
             tuple(getattr(mat, 'legacy_shader_name', '') or mat.name for mat, _, _ in node.mesh.groups))
            for node in ordered_nodes
            if self.target_game in ASS_GAMES and node.props.get('bungie_mesh_type') == 13)
        for node in ordered_nodes:
            foundry_output._raise_if_cancel_requested()
            materials = self.face_materials(node, asset, cache)
            matrix = (Matrix.Identity(4) if node.proxy_parent is not None
                      else node.matrix_world)
            loc, rot, scale = matrix.decompose()
            uniform = max(scale) - min(scale) < 1e-5 and abs(scale[0]) > 0
            rebuilt = Matrix.LocRotScale(loc, rot, scale)
            uniform = uniform and max(abs(matrix[r][c] - rebuilt[r][c]) for r in range(4) for c in range(4)) < 1e-5
            local = ass.Transform((rot.x, rot.y, rot.z, rot.w),
                                  tuple(c * self.to_halo_scale for c in loc),
                                  tuple(scale)) if uniform else ass.Transform()
            pivot = ass.Transform()
            placement = hierarchy.placement(node) if hierarchy is not None and node.proxy_parent is None else None
            local_units = placement is not None or (node.proxy_parent is not None and id(node.proxy_parent) in hierarchy_nodes)
            mesh_units = None
            if placement is not None:
                hierarchy_parent, local, pivot, mesh_units = placement
                uniform = True
                hierarchy_nodes[id(node)] = (pivot, mesh_units)
            elif local_units:
                _, mesh_units = hierarchy_nodes[id(node.proxy_parent)]
            key = (id(node.mesh), tuple(m[0] for m in materials.values()), node.negative_scaling, mesh_units)
            geometry_index = geometries.get(key) if uniform else None
            if geometry_index is None:
                geometry = ass.Geometry('MESH')
                geometry.vertices = self.vertices(node, Matrix.Identity(4) if uniform else matrix, bool(self.bones),
                                                  ass_uvs=self.ass_version >= 5, unit_scale=mesh_units,
                                                  flip_v=self.target_game == 'halo2')
                palette = sorted({b for vertex in geometry.vertices for b, _ in vertex.influences})
                palette_map = {b: i for i, b in enumerate(palette)}
                for vertex in geometry.vertices:
                    vertex.influences = tuple((palette_map[b], weight) for b, weight in vertex.influences)
                geometry.node_indices = list(range(len(palette)))
                triangles = node.mesh.indices.reshape((-1, 3))
                face_order = getattr(node.mesh, 'legacy_face_order', None)
                for face in range(len(triangles)) if face_order is None else face_order:
                    triangle = triangles[face]
                    indices = tuple(int(i) for i in triangle)
                    if node.negative_scaling and not (uniform and (node.matrix_world.is_negative if local_units else scale[0] < 0)):
                        indices = indices[0], indices[2], indices[1]
                    geometry.triangles.append(jms.Triangle(materials[face][0], indices))
                try:
                    removed, repaired = clean_ass_mesh(geometry,
                        preserve_degenerate=self.target_game in ASS_GAMES and self.supports_bsp)
                except ValueError as error:
                    raise ExportCancelled(f'{node.name}: {error}') from error
                if not geometry.triangles:
                    raise ExportCancelled(f'{node.name}: ASS mesh has no non-degenerate triangles')
                # if removed or repaired:
                #     self.warnings.append(
                #         f'{node.name}: removed {removed} zero-area ASS triangles '
                #         f'and recovered {repaired} invalid vertex normals')
                geometry_index = len(asset.geometries)
                asset.geometries.append(geometry)
                if uniform:
                    geometries[key] = geometry_index
                geometry_bones = tuple(b + 1 for b in palette)
            else:
                geometry_bones = next(i.bones for i in asset.instances if i.geometry == geometry_index)
            mesh_type = node.props.get('bungie_mesh_type')
            instance_name = legacy_instance_name(node.name, node.props, mesh_type, self.target_game)
            if decorator:
                instance_name = '%' + node.name.lstrip('%')
            elif mesh_type == 11 and self.target_game in {'halo3', 'halo3odst'}:
                scope = node.props.get('foundry_instance_scope')
                bare_name = '%' + re.sub(r'^\([^)]*\)', '', instance_name.lstrip('%'))
                if not hasattr(asset, 'instance_scopes'):
                    asset.instance_scopes = {}
                asset.instance_scopes[bare_name] = scope
                instance_name = (f"%({scope['permutations'][0]} {scope['region']}){bare_name[1:]}"
                                 if scope is not None else bare_name)
            if node.props.get('foundry_weather_polyhedron'):
                if not instance_name.casefold().startswith('+weather'):
                    suffix = instance_name.rpartition(':')[2].lstrip('+')
                    instance_name = '+weather_' + (suffix or str(len(asset.instances)))
            parent = node_instances.get(id(node.proxy_parent), 1 if decorator else 0)
            if placement is not None:
                parent = hierarchy_parent
            if node.proxy_parent is not None:
                # Proxy coordinates are already local to the owning instance.
                local = hierarchy_nodes[id(node.proxy_parent)][0] if local_units else ass.Transform()
            instance_index = len(asset.instances)
            asset.instances.append(ass.Instance(geometry_index, instance_name, instance_index,
                parent, 0, local, pivot, geometry_bones))
            if (self.supports_bsp and mesh_type in {3, 13} and node.proxy_parent is None
                    and not node.props.get('foundry_weather_polyhedron')):
                precision_instances.append(asset.instances[-1])
            node_instances[id(node)] = instance_index
        if 'markers' in self.export_tag_types or self.supports_bsp:
            xref_geometries = {}
            merged_render = self.target_game in {'halo3', 'halo3odst'}
            region_permutations = defaultdict(set)
            for material in asset.materials:
                region, permutation = material.region_permutation()
                region_permutations[region].add(permutation)
            for node in markers:
                if filter_region and self.supports_bsp and node.region != name:
                    continue
                nwo = node.ob.nwo
                scoped_permutations = (name,)
                if not self.supports_bsp:
                    available = (self.permutations if not filter_markers else
                                 region_permutations[node.region or 'default'] if merged_render else None)
                    scoped_permutations = self.marker_permutations(node, name, available)
                    if not scoped_permutations:
                        continue
                if nwo.marker_type == '_connected_geometry_marker_type_game_instance':
                    try:
                        path, xref_name, identifier = self.xref_record(node)
                    except ValueError as exc:
                        self.warnings.append(f'{exc}. Skipping marker')
                        continue
                    key = path.casefold(), xref_name.casefold()
                    geometry_index = xref_geometries.get(key)
                    if geometry_index is None:
                        geometry_index = len(asset.geometries)
                        xref_geometries[key] = geometry_index
                        asset.geometries.append(ass.Geometry('MESH', xref_path=path, xref_name=xref_name))
                    value = transform(node.matrix_world, self.to_halo_scale)
                    instance_name = ass_reference_prefix(nwo.marker_game_instance_tag_name) + ass_reference_name(node.name)
                    identifier = environment_ids.get(node.ob.ob, identifier)
                    asset.instances.append(ass.Instance(
                        geometry_index, instance_name, identifier, 0, 0,
                        ass.Transform(value.rotation, value.translation), ass.Transform(),
                        tuple(-1 for _ in asset.geometries[geometry_index].node_indices)))
                    continue
                parent = self.parent_index(node)
                matrix = node.matrix_world
                if parent != -1:
                    matrix = self.bones[parent].matrix_world.inverted() @ matrix
                value = transform(matrix, self.to_halo_scale)
                group_name = self.marker_group_name(node)
                marker_name = '#' + group_name
                for permutation in scoped_permutations:
                    marker_name = (f'#({permutation} {node.region or "default"}){group_name}'
                                   if nwo.marker_uses_regions and not self.supports_bsp else '#' + group_name)
                    asset.instances.append(ass.Instance(-1, marker_name, len(asset.instances), parent + 1,
                        0, ass.Transform(value.rotation, value.translation), ass.Transform()))
        for ob in lights:
            data = ob.data
            nwo = data.nwo
            kind = {
                'POINT': 'OMNI_LGT', 'SPOT': 'SPOT_LGT',
                'AREA': 'DIRECT_LGT', 'SUN': 'AMBIENT_LGT',
            }.get(data.type)
            if kind is None:
                self.warnings.append(f'{ob.name}: unsupported legacy light type {data.type}. Skipping light')
                continue
            hotspot = falloff = 0.0
            shape = 0
            aspect = 1.0
            if data.type == 'SPOT':
                falloff = degrees(data.spot_size)
                hotspot = falloff * (1.0 - data.spot_blend)
            elif data.type == 'AREA':
                hotspot = data.size * self.to_halo_scale
                shape = int(data.shape in {'RECTANGLE', 'SQUARE'})
                if data.shape == 'RECTANGLE':
                    aspect = data.size / max(data.size_y, 1e-6)
            near_start = float(getattr(nwo, 'light_near_attenuation_start', 0.0))
            near_end = float(getattr(nwo, 'light_near_attenuation_end', 0.0))
            far_start = float(nwo.light_far_attenuation_start)
            far_end = float(nwo.light_far_attenuation_end)
            light = ass.Light(
                kind, tuple(data.color), float(data.energy), hotspot, falloff,
                int(near_end > 0.0), near_start * self.to_halo_scale,
                near_end * self.to_halo_scale, int(far_end > 0.0),
                far_start * self.to_halo_scale, far_end * self.to_halo_scale,
                shape, aspect,
            )
            geometry_index = len(asset.geometries)
            asset.geometries.append(ass.Geometry('GENERIC_LIGHT', light=light))
            matrix = self.virtual_scene.rotation_matrix @ ob.matrix_world
            value = transform(matrix, self.to_halo_scale)
            asset.instances.append(ass.Instance(
                geometry_index, ob.name, len(asset.instances), 0, 0,
                ass.Transform(value.rotation, value.translation), ass.Transform()))
        if self.target_game in {'halo3', 'halo3odst'} and self.supports_bsp:
            region_material = None
            for region in lightmap_regions:
                matrix = geometry_matrix(region.matrix_world, self.to_halo_scale, self.rotation_correction)
                triangles = lightmap_region_triangles(region, matrix)
                if not triangles:
                    continue
                if region_material is None:
                    region_material = len(asset.materials)
                    asset.materials.append(ass.Material(';', ''))
                geometry = ass.Geometry('MESH')
                for triangle in triangles:
                    a, b, c = map(Vector, triangle)
                    normal = tuple((b - a).cross(c - a).normalized())
                    start = len(geometry.vertices)
                    geometry.vertices.extend(jms.Vertex(point, normal, (), ((0., 0.),), (1., 1., 1.))
                                             for point in triangle)
                    geometry.triangles.append(jms.Triangle(region_material, (start, start + 1, start + 2)))
                asset.instances.append(ass.Instance(
                    len(asset.geometries), '&' + region.name.lower(), len(asset.instances), 0, 0,
                    ass.Transform(), ass.Transform()))
                asset.geometries.append(geometry)
        if self.target_game in {'halo3', 'halo3odst'} and self.supports_bsp:
            from ..legacy.bsp_coordinates import normalize_bsp_coordinates
            normalize_bsp_coordinates(asset, precision_instances, self.target_game)
        if self.target_game in ASS_GAMES and self.supports_bsp:
            # Tool selects the first authored frame beneath the scene wrapper.
            # Keep geometry, references and lights within that same export frame:
            # root-level siblings of retained source frames are otherwise culled.
            for instance in asset.instances:
                if instance.parent >= 0:
                    instance.parent += 1
                instance.bones = tuple(bone + 1 if bone >= 0 else bone for bone in instance.bones)
            asset.instances[0].name = 'Scene Root'
            asset.instances.insert(1, ass.Instance(-1, 'frame ' + name, 0, 0, 0,
                                                  ass.Transform(), ass.Transform()))
        elif self.target_game in {'halo3', 'halo3odst'} and self.bones:
            from ..legacy.ass_model import model_hierarchy
            model_hierarchy(asset, len(self.bones))
        return asset

    @staticmethod
    def animation_extension(animation):
        if animation.overlay:
            return '.jmo'
        if animation.animation_type == 'replacement':
            return '.jmrx' if getattr(animation, 'space', 'object') == 'local' else '.jmr'
        if animation.movement == 'xy' and getattr(animation, 'legacy_controller_frames', None):
            from ..legacy.biped_controller import curved_xy
            if curved_xy(animation.legacy_controller_frames):
                return '.jmt'
        return {'none': '.jmm', 'xy': '.jma', 'xyyaw': '.jmt', 'xyzyaw': '.jmz', 'full': '.jmv'}[animation.movement]

    def legacy_node_checksum(self, nodes):
        if not self.export_settings.legacy_generate_checksum:
            return self.export_settings.legacy_file_checksum
        source = getattr(self, 'halo1_skeleton', None)
        if source is not None and source.matches_nodes(nodes):
            return source.checksum
        return node_checksum(
            nodes, halo1=self.target_game == 'halo1',
            maya_order=self.export_settings.legacy_maya_order)

    def export_cinematic_shots(self, write_intermediates, pending_sources=None):
        """Write an animation source folder for each actor and classic camera."""
        from .classic_cinematic import actor_end_hold

        self.cinematic_scene.shots = self.virtual_scene.shots
        outputs = []
        inventories = defaultdict(set)
        skeletons = set()
        halo1 = self.target_game == 'halo1'
        graph_ext = '.model_animations' if halo1 else '.model_animation_graph'
        clip_ext = '.jmw' if halo1 else '.jmm'
        skeleton_dir = 'models' if halo1 else 'render'
        actor_skeletons = {}
        if self.target_game in {'halo1', 'halo2'} and self.export_settings.cinematic_scope != 'OBJECT':
            from .classic_cinematic import camera_sources
            camera_sources(self, write_intermediates, outputs, inventories)
        for shot in self.virtual_scene.shots:
            for shot_actor, animation in shot.actor_animation.items():
                actor = shot_actor.actor
                if actor.scenario_only or self.target_game in {'halo1', 'halo2'} and actor.ob.nwo.effect_object:
                    continue
                if self.target_game in {'halo1', 'halo2'}:
                    animation.name = f'shot_{shot.index + 1:02d}'
                self.cinematic_scene.actor_animations[actor].append(animation)
                source_dir = Path(self.asset_path, 'objects', self.cinematic_scene.name, filename(actor.name))
                actor.graph = str(source_dir.relative_to(self.data_dir) / (actor.name + graph_ext))
                source = source_dir / 'animations' / (filename(animation.name) + clip_ext)
                in_scope = shot.in_scope and shot_actor.in_scope
                if halo1 and not (in_scope and write_intermediates) and not source.is_file():
                    legacy_source = source.with_suffix('.jmm')
                    if legacy_source.is_file():
                        source = legacy_source
                inventories[source_dir].add(source)
                if not in_scope:
                    continue
                end_hold = actor_end_hold(self.target_game, actor.original_tag)
                if end_hold and shot.frame_count > 32767 - end_hold:
                    raise ExportCancelled(f'{actor.name}: Halo 1 actor shots can contain at most {32767 - end_hold} frames')
                self.cinematic_graph_actors[actor.graph] = actor
                if not write_intermediates:
                    if not source.is_file():
                        raise ExportCancelled(f'No cinematic animation source was found: {source}. Run Full Export first')
                    if not (source_dir / skeleton_dir / f'{actor.name}.jms').is_file():
                        raise ExportCancelled(f'No cinematic skeleton source was found for {actor.name}. Run Full Export first')
                    if self.target_game in {'halo1', 'halo2'}:
                        from .classic_cinematic import check_source_frames
                        check_source_frames(source, shot.frame_count, end_hold=end_hold)
                    continue
                bones = list(shot_actor.bones or ())
                if not actor.node_order or {bone.name for bone in bones} != set(actor.node_order):
                    raise ExportCancelled(f'{actor.name}: cinematic skeleton must match the actor render model nodes')
                bones.sort(key=lambda bone: actor.node_order[bone.name])
                indices = {bone.name: index for index, bone in enumerate(bones)}
                parents = {bone.name: indices.get(bone.parent.name, -1) if bone.parent else -1 for bone in bones}
                if source_dir not in skeletons:
                    outputs.append((source_dir / skeleton_dir / f'{actor.name}.jms', self.cinematic_skeleton(actor)))
                    skeletons.add(source_dir)
                    if self.target_game == 'halo1' and actor.render_model:
                        with RenderModelMetadataTag(path=actor.render_model) as model:
                            actor_skeletons[actor] = Halo1Skeleton.from_document(model)
                if halo1:
                    from .classic_cinematic import anchor_pose, transform_animation_roots
                    transform_animation_roots(animation, parents, anchor_pose(self, self.cinematic_scene))
                outputs.append((source, self.cinematic_jma_text(animation, bones, parents, actor_skeletons.get(actor),
                                                               end_hold=end_hold)))
        if self.target_game in {'halo1', 'halo2'}:
            from .classic_cinematic import finish_scene_playback
            finish_scene_playback(self)
        if not write_intermediates:
            return
        if pending_sources is not None:
            pending_sources.append((outputs, inventories))
        else:
            self.write_cinematic_sources(outputs, inventories)

    def write_cinematic_sources(self, outputs, inventories):
        write_outputs(outputs, maya_order=self.export_settings.legacy_maya_order, source_root=self.asset_path)
        if not self.current_shot_only and not self.selected_cinematic_objects_only:
            for source_dir, expected in inventories.items():
                if self.export_settings.cinematic_scope != 'CAMERA' or source_dir in self.cinematic_camera_graphs:
                    prune_intermediates(source_dir, expected, {source_dir / 'animations': ANIMATION_EXTENSIONS})
        elif self.target_game == 'halo1':
            prune_animation_variants(self.asset_path, (path for path, _ in outputs))

    def cinematic_jma_text(self, animation, bones, parents, source_skeleton=None, *, end_hold=0):
        # Tool removes one terminal sample from base animation sources.
        samples = 1 + end_hold
        held_tracks = [
            (name, positions + positions[-3:] * samples, rotations + rotations[-4:] * samples,
             scales + scales[-9:] * samples)
            for name, positions, rotations, scales in animation.legacy_tracks
        ]
        held = SimpleNamespace(frame_count=animation.frame_count + samples, legacy_tracks=held_tracks)
        return self.jma_text(held, bones=bones, bone_parents=parents, source_skeleton=source_skeleton)

    def cinematic_skeleton(self, actor):
        """Tool requires a render JMS even when only compiling an actor graph."""
        if actor.render_model is None:
            bones = [actor.ob.data.bones[name] for name in actor.node_order]
            skeleton = jms.JMS(name=actor.name, version=self.jms_version)
            rotation = self.virtual_scene.rotation_matrix
            skeleton.nodes = [jms.Node(bone.name,
                actor.node_order.get(bone.parent.name, -1) if bone.parent else -1,
                transform(rotation @ actor.ob.matrix_world @ bone.matrix_local, self.to_halo_scale))
                for bone in bones]
            skeleton.checksum = self.legacy_node_checksum(skeleton.nodes)
            return skeleton
        path = (actor.render_model if self.target_game == 'halo1'
                else Path(actor.render_model).with_suffix('.render_model'))
        with RenderModelMetadataTag(path=path) as model:
            nodes = model.nodes()
        world = {}

        def world_matrix(index):
            if index not in world:
                node = nodes[index]
                x, y, z, w = node.rotation
                rotation = Quaternion((w, x, y, z))
                if self.target_game == 'halo1':
                    rotation.invert()
                local = Matrix.LocRotScale(Vector(node.translation) * 100, rotation, Vector((1, 1, 1)))
                world[index] = world_matrix(node.parent_index) @ local if node.parent_index != -1 else local
            return world[index]

        skeleton = jms.JMS(name=actor.name, version=self.jms_version)
        skeleton.nodes = [jms.Node(node.name, node.parent_index, transform(world_matrix(index)))
                          for index, node in enumerate(nodes)]
        skeleton.checksum = self.legacy_node_checksum(skeleton.nodes)
        return skeleton

    def write_cinematic_graphs(self):
        if self.export_settings.cinematic_scope == 'CAMERA':
            return
        for graph_path, actor in self.cinematic_graph_actors.items():
            source_dir = Path(graph_path).parent
            destination = Path(self.tags_dir, graph_path)
            if destination.is_file():
                with AnimationGraphTag(path=graph_path) as graph:
                    set_actor_animation_compression(graph, actor)
            print(f'--- Compiling cinematic animation graph: {actor.name}')
            self._run_import_tool(['model-animations', source_dir], event_level=self.export_settings.event_level)
            destination = Path(self.tags_dir, graph_path)
            if not destination.is_file():
                raise ExportCancelled(f'Tool did not create the cinematic animation graph: {destination}')
            with AnimationGraphTag(path=graph_path) as graph:
                expected = {animation.name for scene in self.cinematic_scenes
                            for candidate, animations in scene.actor_animations.items()
                            if candidate.graph == graph_path for animation in animations}
                compiled = {compiled_animation_name_key(name, self.target_game)
                            for name in graph.animation_names()}
                missing = {name for name in expected
                           if compiled_animation_name_key(name, self.target_game) not in compiled}
                if missing:
                    raise ExportCancelled(f'{actor.name}: Tool did not compile cinematic animations: {", ".join(sorted(missing))}')
                if graph.get_nodes() != list(actor.node_order or ()):
                    raise ExportCancelled(f'{actor.name}: compiled cinematic skeleton does not match the render model')
                compression_changed = set_actor_animation_compression(graph, actor)
            if compression_changed:
                # New shot animations only acquire entries on the first compilation.
                self._run_import_tool(['model-animations', source_dir], event_level=self.export_settings.event_level)
                with AnimationGraphTag(path=graph_path) as graph:
                    set_actor_animation_compression(graph, actor)

    def jma_text(self, animation, *, bones=None, bone_parents=None, source_skeleton=None):
        bones = self.bones if bones is None else bones
        bone_parents = self.bone_parents if bone_parents is None else bone_parents
        tracks = {name: (positions, rotations, scales) for name, positions, rotations, scales in animation.legacy_tracks}
        replacement_frames = None
        if self.target_game in {'halo2', 'halo3', 'halo3odst'} and getattr(animation, 'animation_type', None) == 'replacement':
            from ..legacy.halo2_replacement import export_tracks, world_frames
            tracks = export_tracks(tracks, getattr(animation, 'source_authoring_data', ''),
                                   animation.frame_count, self.to_halo_scale)
            replacement_frames = world_frames(tracks, [b.name for b in bones], bone_parents, animation.frame_count)
        stream = io.StringIO()
        w = TextWriter(stream, decimal_places=6 if self.target_game == 'halo1' else None)
        nodes = hierarchy([jms.Node(b.name, bone_parents[b.name], jms.Transform((0, 0, 0, 1), (0, 0, 0))) for b in bones], halo1=self.target_game == 'halo1', maya_order=self.export_settings.legacy_maya_order)
        source = source_skeleton or getattr(self, 'halo1_skeleton', None)
        if source is not None:
            nodes = source.apply(nodes)
        w.line(self.jma_version)
        if self.jma_version >= 16394:
            w.line(self.legacy_node_checksum(nodes))
        for value in (animation.frame_count, round(1 / self.virtual_scene.time_step), 1, self.asset_name, len(bones)):
            w.line(value)
        if self.jma_version < 16394:
            w.line(source_skeleton.checksum if source_skeleton else self.legacy_node_checksum(nodes))
        for node in nodes:
            w.line(node.name)
            if self.jma_version >= 16394:
                w.line(node.parent)
            else:
                w.line(node.child)
                w.line(node.sibling)
        for frame in range(animation.frame_count):
            world = {}

            def world_matrix(bone):
                if bone.name in world:
                    return world[bone.name]
                positions, rotations, scales = tracks[bone.name]
                scale = [scales[frame * 9 + i] for i in (0, 4, 8)]
                x, y, z, q = rotations[frame * 4:frame * 4 + 4]
                matrix = Matrix.LocRotScale(Vector(positions[frame * 3:frame * 3 + 3]), Quaternion((q, x, y, z)), Vector(scale))
                parent = bone_parents[bone.name]
                world[bone.name] = (world_matrix(bones[parent]) @ matrix
                                    if self.jma_version >= 16394 and parent != -1 else matrix)
                return world[bone.name]

            for bone in bones:
                if replacement_frames is not None:
                    position, rotation, output_scale = replacement_frames[frame][bone.name]
                    if self.jma_version <= 16394:
                        rotation = (-rotation[0], -rotation[1], -rotation[2], rotation[3])
                    value = jms.Transform(rotation, tuple(x*self.to_halo_scale for x in position))
                else:
                    matrix = world_matrix(bone)
                    value = transform(matrix, self.to_halo_scale, self.jma_version <= 16394)
                    output_scale = matrix.to_scale()[0]
                if self.mirror:
                    mirror_transform(value)
                w.vector(value.translation)
                w.vector(value.rotation)
                if self.target_game == 'halo1':
                    output_scale = round(output_scale, 2)
                w.vector((output_scale,))
        if self.jma_version >= 16395:
            controller = getattr(animation, 'legacy_controller_frames', ())
            w.line(int(bool(controller)))
            for matrix in controller:
                value = transform(matrix, self.to_halo_scale, False)
                w.vector(value.translation)
                w.vector(value.rotation)
                w.line(1)
        return stream.getvalue()


def export_legacy_cinematic(export, collection_view_layer=None):
    """Sample cinematic scenes for the JMS/ASS exporters."""
    context = export.context
    scene_settings = export.scene_settings
    settings = export.export_settings
    start_scene = context.scene
    scenes = []
    seen = set()
    export.cinematic_graph_actors = {}
    export.cinematic_camera_graphs = {}
    export.cinematic_camera_openings = {}
    pending_sources = None
    try:
        for index, item in enumerate(scene_settings.cinematic_scenes):
            if not item.name.strip() or item.scene is None or item.scene not in set(bpy.data.scenes):
                utils.print_warning(f'Cinematic Scene Index {index} has no valid scene ID or Blender scene, skipping')
                continue
            filename(f'{export.asset_name}_{item.name}')
            if export.target_game in {'halo1', 'halo2'}:
                filename(item.name)
            if item.scene not in seen:
                scenes.append(item)
                seen.add(item.scene)
        selected = [item for item in scenes if not settings.current_scene_only or item.scene == start_scene]
        if not selected:
            raise ExportCancelled('No valid scenes to export')
        names = [f'{export.asset_name}_{item.name}'.casefold() for item in scenes]
        if len(names) != len(set(names)):
            raise ExportCancelled('Cinematic scene IDs must be unique')
        if export.target_game in {'halo1', 'halo2'}:
            from .classic_cinematic import prepare_playback
            prepare_playback(export, selected, scenes)
            if export.target_game == 'halo1' and export.classic_playback is not None:
                pending_sources = []
        write_tags = settings.export_mode in {'FULL', 'TAGS'}
        write_intermediates = settings.export_mode in {'FULL', 'GRANNY'}
        source_stage = "Writing source files" if write_intermediates else "Checking source files"
        sources_end = 0.55 if write_tags else 0.98
        scene_span = (sources_end - 0.05) / len(selected)
        for index, item in enumerate(selected):
            start = 0.05 + index * scene_span
            mapped = start + 0.25 * scene_span
            built = start + 0.45 * scene_span
            sampled = start + 0.85 * scene_span
            foundry_output.operation_stage(f"Processing {item.scene.name}", start, mapped)
            if context.scene != item.scene:
                context.window.scene = item.scene
            export.new_scene(item.name, item)
            try:
                export.ready_scene(collection_view_layer)
                export.get_initial_export_objects()
                export.map_halo_properties()
                foundry_output.operation_stage("Building export scene", mapped, built)
                export.set_template_node_order()
                export.create_virtual_tree()
                foundry_output.operation_stage("Sampling cinematic shots", built, sampled)
                export.sample_shots()
                foundry_output.operation_stage(source_stage, sampled, start + scene_span)
                export.export_cinematic_shots(write_intermediates, pending_sources)
                export.report_warnings()
            finally:
                export.restore_scene()
        # Retain the root's complete scene list during a current-scene export.
        processed = {scene.scene: scene for scene in export.cinematic_scenes}
        export.cinematic_scenes = [processed.get(item.scene) or CinematicScene(
            export.asset_path_relative, f'{export.asset_name}_{item.name}',
            item.scene, item, scene_settings) for item in scenes]
        if write_tags:
            foundry_output.operation_stage("Writing cinematic tags", sources_end, 0.98)
            if export.target_game in {'halo1', 'halo2'}:
                from .classic_cinematic import write_tags
                write_tags(export, pending_sources or ())
            else:
                export.write_cinematic_graphs()
                export.postprocess_tags()
    finally:
        if context.scene != start_scene:
            from . import _schedule_scene_restore
            _schedule_scene_restore(context.window, start_scene)
        os.chdir(export.original_cwd)


def export_legacy_asset(context, asset_name, asset_path, scene_settings, export_settings, single_animation,
                        collection_view_layer=None, *, for_cache_build=False, object_scope=None):
    project = utils.get_project(scene_settings.scene_project)
    if not project or project.game not in VERSIONS:
        raise ExportCancelled('JMS/ASS export requires an H1, H2, H3 or ODST project')
    from ..game_capabilities import unsupported_legacy_clip, validate_legacy_animation
    skipped_clips = set()
    warnings = []
    if single_animation:
        from ..single_animation import resolve_settings
        resolve_settings(scene_settings, project.game, Path(bpy.data.filepath).stem)
    if (scene_settings.asset_type in {'model', 'sky', 'animation', 'single_animation'}
            and export_settings.export_animations != 'NONE'):
        if project.game == 'halo1' and scene_settings.parent_animation_graph.strip():
            warnings.append('Ignoring the parent animation graph, which Halo 1 does not support')
        try:
            if single_animation:
                validate_legacy_animation(scene_settings, project.game, asset_name)
            else:
                for index, animation in enumerate(scene_settings.animations):
                    if not animation.export_this:
                        continue
                    selected = (export_settings.export_animations != 'ACTIVE'
                                or index == scene_settings.active_animation_index)
                    if reason := unsupported_legacy_clip(animation, project.game, animation.name):
                        skipped_clips.add(animation.name)
                        if selected:
                            warnings.append(f'Skipping animation. {reason}')
                    elif selected:
                        validate_legacy_animation(animation, project.game, animation.name)
        except ValueError as exc:
            raise ExportCancelled(str(exc)) from exc
    cinematic = scene_settings.asset_type == 'cinematic'
    if not cinematic and scene_settings.asset_type not in {'model', 'sky', 'scenario', 'prefab', 'particle_model', 'decorator_set', 'animation', 'single_animation', 'multi_model', 'multi_prefab'}:
        raise ExportCancelled(f'JMS/ASS export does not support {scene_settings.asset_type} assets')
    single_name = Path(bpy.data.filepath).stem if single_animation else ''
    if single_animation and project.game == 'halo1' and len(single_name) >= 32:
        utils.print_warning(f'{single_name}: Halo 1 animation names must be shorter than 32 characters. Skipping animation')
        return
    write_intermediates = export_settings.export_mode in {'FULL', 'GRANNY'}
    write_tags = export_settings.export_mode in {'FULL', 'TAGS'}
    if write_intermediates and project.game == 'halo1' and scene_settings.asset_type == 'scenario':
        utils.normalize_scenario_mesh_types(scene_settings, project.game)
    if not asset_path and single_animation:
        asset_path = str(Path(bpy.data.filepath).parent.parent)
    path = Path(asset_path).resolve()
    # Keep tag names and paths tied to the selected legacy asset folder even if
    # an operator entered with a stale ExportHelper filename.
    asset_name = path.name
    data = Path(utils.get_data_path()).resolve()
    if not path.is_relative_to(data) or path == data:
        raise ExportCancelled('Legacy exports must be inside an asset folder below the project data directory')
    halo2_model = project.game == 'halo2' and scene_settings.asset_type in {'model', 'sky', 'multi_model'}
    if halo2_model and write_tags and not write_intermediates:
        validate_halo2_render(path / 'render')
    if project.game in {'halo2', 'halo3', 'halo3odst'} and single_animation and write_tags and not write_intermediates:
        validate_animation_sources(path, game=project.game)
    if cinematic:
        ensure_asset_marker(path, data, scene_settings)
    export = LegacyExportScene(context, '', '', scene_settings.asset_type, asset_name, str(path), False,
                               export_settings, scene_settings, context.scene)
    export.skipped_legacy_animations.update(skipped_clips)
    if not write_intermediates:
        for warning in warnings:
            utils.print_warning(warning)
    if cinematic:
        return export_legacy_cinematic(export, collection_view_layer)
    lightmaps = (write_tags and not for_cache_build and scene_settings.asset_type == 'scenario'
                 and export_settings.lightmap_structure)
    if not write_tags:
        sources_end = 0.98
    elif not write_intermediates:
        sources_end = 0.18
    else:
        sources_end = 0.30 if lightmaps else 0.55
    scene_span = sources_end - 0.05
    processed = 0.05 + 0.25 * scene_span if write_intermediates else sources_end
    built = 0.05 + 0.45 * scene_span
    sampled = 0.05 + 0.75 * scene_span
    mapped = export.begin_scene_processing("Processing export scene", 0.05, processed)
    export.new_scene('default')
    try:
        export.warnings.extend(warnings)
        export.ready_scene(collection_view_layer, object_scope=object_scope)
        export.get_initial_export_objects()
        ensure_asset_marker(path, data, scene_settings)
        export.map_halo_properties()
        export.export_materials(mapped, processed)
        if project.game == 'halo1' and not single_animation and scene_settings.asset_type == 'scenario':
            export.prepare_halo1_material_shaders('shader_environment')
        if project.game == 'halo2':
            export.prepare_halo2_water()
            if write_tags and export_settings.material_export != 'NONE':
                export.prepare_halo2_material_emissives(write_intermediates)
        if write_intermediates:
            # Legacy serializers apply a shared deterministic order without tag templates.
            foundry_output.operation_stage("Building export scene", processed, built)
            export.create_virtual_tree()
            foundry_output.operation_stage("Sampling animations", built, sampled)
            export.sample_animations(single_animation)
            foundry_output.operation_stage("Writing source files", sampled, sources_end)
            wrote_intermediates = export.export_legacy(single_animation)
            export.report_warnings()
            if not wrote_intermediates:
                write_tags = False
    finally:
        try:
            export.restore_scene()
        finally:
            os.chdir(export.original_cwd)

    if write_tags:
        tags_end = 0.63 if lightmaps else 0.98
        foundry_output.operation_stage("Writing tags", sources_end, tags_end)
        try:
            if halo2_model:
                # Partial exports retain other permutations on disk. Check the
                # complete batch before animation/template preprocessing too.
                validate_halo2_render(path / 'render')
            warnings_before_tags = len(export.warnings)
            if export.is_prefab_donor:
                from .prefab_asset import build_prefab
                build_prefab(export)
                return export
            # Classic scenario compilation creates the scenario tag later in
            # write_tags, so it cannot be opened during preprocessing.
            classic_scenario = scene_settings.asset_type == 'scenario'
            if project.game != 'halo1' and not classic_scenario:
                export.preprocess_tags()
            export.write_tags(single_animation, postprocess=True)
            if lightmaps:
                foundry_output.operation_stage("Lightmapping", tags_end, 0.98)
                scenario_path = Path(export.asset_path_relative, export.asset_name)
                scenario_tag = Path(export.tags_dir, scenario_path).with_suffix('.scenario')
                with ScenarioDocument(scenario_tag, tags_root=export.tags_dir,
                                      game=project.game) as scenario:
                    block = scenario.block(scenario.tag.root(), 'structure bsps')
                    bsps = [reference.ShortName for entry in block
                            if (reference := scenario.reference(entry, 'structure bsp')) is not None]
                if not export_settings.lightmap_all_bsps:
                    bsp = export_settings.lightmap_specific_bsp
                    if bsp not in bsps:
                        raise ExportCancelled(f'Specified BSP [{bsp}] does not exist in {scenario_tag}')
                    bsps = [bsp]
                if project.game == 'halo1':
                    run_halo1_lightmapper(str(scenario_path), bsps, export_settings)
                else:
                    result = run_lightmapper(
                        False, str(scenario_path), export_settings.lightmap_quality,
                        lightmap_all_bsps=export_settings.lightmap_all_bsps,
                        lightmap_specific_bsp=export_settings.lightmap_specific_bsp,
                        lightmap_region=(export_settings.lightmap_region.name
                                         if project.game in {'halo3', 'halo3odst'}
                                         and utils.pointer_ob_valid(export_settings.lightmap_region) else ''),
                        cpu_threads=export_settings.lightmap_threads, structure_bsps=bsps,
                    )
                    if result.lightmap_failed:
                        raise ExportCancelled(result.lightmap_message)
            for warning in export.warnings[warnings_before_tags:]:
                utils.print_warning(warning)
        finally:
            os.chdir(export.original_cwd)
    return export
