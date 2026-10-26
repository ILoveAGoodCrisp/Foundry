

import ctypes
import bpy
import os
import time

from ..tags.bitmap import BitmapTag
from ..tags.scenario import ScenarioMetadataTag
from .. import utils
from pathlib import Path

from .tag_farm import FarmOperator, FarmRun, scenario_path

class Cubemap:
    def __init__(self, x, y, z) -> None:
        self.x = x
        self.y = y
        self.z = z
        self.checksum_pair = self._registration_points()
        
    def _registration_points(self) -> tuple[int, int]:
        checksum = self._calculate_checksum()
        # The checksum occupies two signed 16-bit registration-point components.
        return ctypes.c_int16(checksum).value, ctypes.c_int16(checksum >> 16).value
    
    def _calculate_checksum(self) -> int:
        x, y, z = int(self.x * 10), int(self.y * 10), int(self.z * 10)
        uVar1 = (y + -456204533) & 0xFFFFFFFF
        uVar4 = ((z + -456204533 ^ uVar1) - (uVar1 >> 0x12 ^ uVar1 * 0x4000)) & 0xFFFFFFFF
        uVar3 = ((-456204533 + x ^ uVar4) - (uVar4 >> 0x15 ^ uVar4 * 0x800)) & 0xFFFFFFFF
        uVar2 = ((uVar1 ^ uVar3) - (uVar3 * 0x2000000 ^ uVar3 >> 7)) & 0xFFFFFFFF
        uVar4 = ((uVar4 ^ uVar2) - (uVar2 >> 0x10 ^ uVar2 * 0x10000)) & 0xFFFFFFFF
        uVar1 = ((uVar4 ^ uVar3) - (uVar4 >> 0x1c ^ uVar4 * 0x10)) & 0xFFFFFFFF
        uVar1 = ((uVar2 ^ uVar1) - (uVar1 >> 0x12 ^ uVar1 * 0x4000)) & 0xFFFFFFFF
        return (uVar4 ^ uVar1) - (uVar1 * 0x1000000 ^ uVar1 >> 8)

class CubemapFarm:
    def __init__(self, scenario_path) -> None:
        self.game = utils.get_game()
        self.scenario_path = scenario_path
        self.scenario_path_no_ext = str(Path(scenario_path).with_suffix(""))
        self.project_dir = Path(utils.get_project_path())
        self.cubemaps_dir = Path(self.project_dir, "cubemaps")
        
    def ensure_cubemap_points(self):
        with ScenarioMetadataTag(path=self.scenario_path) as scenario:
            if scenario.ensure_default_cubemap():
                print("Scenario has no cubemaps, adding default cubemap at position 0.0,0.0,0.6")
    
    def start_capture(self):
        return FarmRun(self.scenario_path, 'cubemap', self.cubemaps_dir, clear=True)

    def launch_game(self):
        self.generated_sources = self.start_capture().wait()

    def write_cubemap_bitmaps(self):
        if not self.cubemaps_dir.exists():
            return f"No cubemap source files found at {str(Path(self.project_dir, 'cubemaps'))}"
        is_halo3 = self.game in {"halo3", "halo3odst"}
        index_map = {}
        if is_halo3:
            # H3/ODST write DDS faces directly into cubemaps, without BSP folders.
            has_sources = any(path.is_file() and path.stat().st_size
                              for path in self.cubemaps_dir.glob("cubemap_*.dds"))
        else:
            index_map = self._bsp_cubemap_index_map()
            has_sources = any(index_map.values())
        if not has_sources:
            return f"No valid cubemap source files found at {str(Path(self.project_dir, 'cubemaps'))}"
        with ScenarioMetadataTag(path=self.scenario_path) as scenario:
            positions = scenario.cubemap_positions()
            if not positions:
                return "Scenario has no cubemaps"
        
            print("--- Generating cubemap bitmap tag")
            utils.run_tool(["cubemaps", self.scenario_path_no_ext, self.cubemaps_dir])
            bitmap_references = scenario.set_cubemap_bitmap_references()
            if is_halo3:
                return ""

            cubemaps = [Cubemap(*position) for position in positions]
            print("\n--- Fixing up cubemap bitmap checksums")
                
            for bsp_index, _, bitmap_reference in bitmap_references:
                bitmap_path = Path(bitmap_reference.Filename)
                if bitmap_path.exists():   
                    with BitmapTag(path=bitmap_path) as bitmap:
                        bitmap_cubemap_indices = index_map.get(bsp_index, None)
                        if bitmap_cubemap_indices is None: continue
                        registration_points = {}
                        for bitmap_index in range(len(bitmap.block_bitmaps)):
                            current_cubemap_index = bitmap_cubemap_indices[bitmap_index]
                            registration_points[bitmap_index] = cubemaps[current_cubemap_index].checksum_pair
                        bitmap.set_registration_points(registration_points)
                        
        return ""
                
    def _bsp_cubemap_index_map(self) -> dict:
        index_map = {}
        for item in self.cubemaps_dir.iterdir():
            if item.is_dir() and item.name.startswith("bsp"):
                current_bsp_index = int(item.name[3:])
                index_set = set()
                for file in item.iterdir():
                    if file.name.startswith("cubemap_"):
                        cubemap_index = int(file.with_suffix("").name.split("_")[1])
                        index_set.add(cubemap_index)
                        
                index_map[current_bsp_index] = sorted(index_set)
        
        return index_map
                        

class NWO_OT_Cubemap(FarmOperator, bpy.types.Operator):
    bl_idname = "nwo.cubemap"
    bl_label = "Cubemap Farm"
    bl_description = "Generates Cubemaps for a scenario"
    bl_options = {"INTERNAL"}

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid() and utils.supports_game_feature('cubemap_farm')
        
    filepath: bpy.props.StringProperty(
        name='Scenario Filepath',
        subtype='FILE_PATH',
        description="Path to the scenario tag to generate a cubemap bitmap for",
        options={"HIDDEN"},
    )
    
    filter_glob: bpy.props.StringProperty(
        default="*.scenario",
        options={"HIDDEN", "SKIP_SAVE"},
    )
    
    launch_game: bpy.props.BoolProperty(
        name="Generate Cubemap Source files",
        description="Launch TagTest, generate cubemap sources automatically, then build their bitmap tags",
        default=True,
    )

    def execute(self, context):
        if not utils.require_game_feature(self, 'cubemap_farm'):
            return {'CANCELLED'}
        scene_nwo_export = utils.get_export_props()
        try:
            farm = CubemapFarm(scenario_path(self.filepath))
        except (OSError, ValueError, RuntimeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        utils.clear_output()
        if scene_nwo_export.show_output:
            utils.show_output()  # open Foundry Output so users can see progress
            print(f"►►► CUBEMAP FARM ◄◄◄")
        self._farm = farm
        try:
            farm.ensure_cubemap_points()
            if self.launch_game:
                run = farm.start_capture()
                return self.start_capture(context, farm, run)
            return self.finish_farm()
        except Exception as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

    def finish_farm(self):
        start = time.perf_counter()
        message = self._farm.write_cubemap_bitmaps()
        if message:
            self.report({'WARNING'}, message)
            utils.print_warning("\n Cubemap farm cancelled")
            return {"CANCELLED"}
        end = time.perf_counter()
        print("\n-----------------------------------------------------------------------")
        print(f"Cubemaps generated in {utils.human_time(end - start, True)}")
        print("-----------------------------------------------------------------------")
        self.report({'INFO'}, 'Cubemaps generated')
        return {"FINISHED"}
    
    def invoke(self, context, event):
        scene_nwo = utils.get_scene_props()
        tags_dir = utils.get_tags_path() + os.sep
        self.filepath = tags_dir
        if utils.valid_nwo_asset() and scene_nwo.asset_type == "scenario":
            asset_path, asset_name = utils.get_asset_info()
            if asset_path and asset_name:
                self.filepath = str(Path(tags_dir, asset_path, asset_name).with_suffix(".scenario"))
                
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}
    
    def draw(self, context):
        layout = self.layout
        # layout.prop(self, "scenario_path")
        layout.prop(self, "launch_game")
