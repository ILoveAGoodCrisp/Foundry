from enum import Enum
from math import degrees, radians
import os
from pathlib import Path
import time
import bpy
import json
from uuid import uuid4
from subprocess import CalledProcessError

from .cubemap import CubemapFarm

from .imposter_farm import ImposterFarm

from ..game.patches import ToolPatcher

from .scenario.lightmap import run_lightmapper, run_halo1_lightmapper
from .cache_profiles import CACHE_PROFILES, cache_build_command
from ..game_capabilities import LEGACY_GAMES, CORINTH_GAMES

from ..tags.scenario import ScenarioMetadataTag
from .. import foundry_output, utils

mcc_reach_sounds = {
       "english.fsb",
       "english.fsb.info",
       "french.fsb",
       "french.fsb.info",
       "german.fsb",
       "german.fsb.info",
       "italian.fsb",
       "italian.fsb.info",
       "mexican.fsb",
       "mexican.fsb.info"
       "sfx.fsb",
       "sfx.fsb.info",
       "spanish.fsb",
       "spanish.fsb.info"
}

mcc_halo4_sounds = {
    "sfxbank.pck",
    "sfxbank_dlc.pck",
    "sfxstream.pck",
    "sfxstream_dlc.pck",
    "english(us)\\dlc.pck",
    "english(us)\\soundbank.pck",
    "english(us)\\soundstream.pck",
    "french(france)\\dlc.pck",
    "french(france)\\soundbank.pck",
    "french(france)\\soundstream.pck",
    "german\\dlc.pck",
    "german\\soundbank.pck",
    "german\\soundstream.pck",
    "italian\\dlc.pck",
    "italian\\soundbank.pck",
    "italian\\soundstream.pck",
    "spanish(mexico)\\dlc.pck",
    "spanish(mexico)\\soundbank.pck",
    "spanish(mexico)\\soundstream.pck",
    "spanish(spain)\\dlc.pck",
    "spanish(spain)\\soundbank.pck",
    "spanish(spain)\\soundstream.pck",
}

mcc_halo2amp_sounds = {
    "sfxbank.pck",
    "sfxstream.pck",
    "english(us)\\soundbank.pck",
    "english(us)\\soundstream.pck",
}
    
class ScenarioType(Enum):
    CAMPAIGN = 0
    MULTIPLAYER = 1
    FIREFIGHT = 2
    
class CacheBuilder:
    def __init__(self, scenario_path: Path, context: bpy.types.Context, mp_validation: bool, own_asset: bool, halo1_mode='classic'):
        self.project_dir = utils.get_project_path()
        self.tags_dir = Path(utils.get_tags_path())
        self.game = utils.get_game(use_external=False)
        self.profile = CACHE_PROFILES[self.game]
        self.halo1_mode = halo1_mode
        self.scenario = scenario_path.with_suffix("")
        self.mod_name = self.scenario.name
        self.map = Path(self.project_dir, self.profile.output_folder, f"{self.mod_name}.map")
        self.mcc_mods = Path(self.project_dir, "MCC")
        self.mod_dir = Path(self.mcc_mods, self.mod_name)
        self.game_engine = utils.project_game_for_mcc(context)
        self.scenario_type = ScenarioType.CAMPAIGN
        self.context = context
        self.do_mp_validation = False
        self.zone_sets = None
        self.bsps = None
        self.mp_object_types = None

        if self.game_engine == "HaloReach":
            self.sound_dir = Path(self.project_dir, "fmod", "pc")
        else:
            self.sound_dir = Path(self.project_dir, "sound", "pc")
        
        with ScenarioMetadataTag(path=scenario_path) as tag:
            if tag.survival_mode():
                self.scenario_type = ScenarioType.FIREFIGHT
            elif tag.read_scenario_type() == 1:
                self.scenario_type = ScenarioType.MULTIPLAYER
                
            self.do_mp_validation = mp_validation and self.scenario_type != ScenarioType.CAMPAIGN
                
            self.zone_sets = tag.zone_set_names()
            
            self.bsps = tag.get_bsp_names()
                
            if self.do_mp_validation and own_asset:
                self._multiplayer_validation(tag)
                
    def _validate_required_resources(self, tag: ScenarioMetadataTag):
        is_mp = self.scenario_type == ScenarioType.MULTIPLAYER
        if is_mp:
            default = (r"levels\multi\multiplayer.scenario_required_resource" if self.game == "reach"
                       else r"levels\multi\mp_required_resources.scenario_required_resource")
        else:
            default = r"levels\firefight\firefight_required_resources.scenario_required_resource"
        try:
            reference = tag.required_resources()
        except ValueError as exc:
            utils.print_warning(str(exc))
            return False
        path = reference.RelativePathWithExtension if reference else default
        if self.game == "reach":
            from ..tags.scenario_structure_inspection import check_required_resources
            from ..tags.scenario_world_references import REQUIRED_RESOURCES, assign
            if reference and reference.Extension != "scenario_required_resource":
                utils.print_warning(f"Required Resources expects a scenario_required_resource tag. The scenario references {path}.")
                return False
            report = check_required_resources(tag, path)
            if report.issues:
                for issue in report.issues:
                    utils.print_warning(f"{issue.owner} · {issue.path}. {issue.detail}")
                return False
            if reference is None:
                assign(tag, REQUIRED_RESOURCES, path)
                tag.tag_has_changes = True
        elif reference is None:
            if not (self.tags_dir / path).is_file():
                utils.print_warning(f"Required resources file is missing at {path}")
                return False
            tag.set_required_resources(path)
        if reference is None:
            print(f"--- Added reference to {path}")
        else:
            print(f"--- Required resources validated: {path}")
        return True

    def _multiplayer_validation(self, tag: ScenarioMetadataTag):
        if self.game in LEGACY_GAMES:
            if not tag.player_starting_transforms():
                utils.print_warning('Scenario has no player starting locations. Add player starts before playing the cache')
            return
        is_mp = self.scenario_type == ScenarioType.MULTIPLAYER
        type_txt = "multiplayer" if is_mp else "firefight"
        print(f"\n\n{type_txt.capitalize()} Validation")
        print("-----------------------------------------------------------------------\n")
        resources_valid = self._validate_required_resources(tag)
        if not resources_valid and self.game != 'reach':
            return
            
        if is_mp: # Don't do this for firefight
            initial_spawn_point = r"objects\multi\spawning\initial_spawn_point.scenery"
                
            # Abort if child scenarios
            if tag.corinth and tag.has_child_scenarios():
                return print(f"Scenario has child scenarios, skipping spawn point check. If you do not spawn in MCC, then you will need to set up initial spawn points with the following tag: {initial_spawn_point}")
            
            # Check for initial spawn points tags
            if not Path(self.tags_dir, initial_spawn_point).exists():
                return utils.print_warning(f"Cannot validate MP spawns. Failed to find initial spawn point tag: {initial_spawn_point}")
            
            respawn_point = r"objects\multi\spawning\respawn_point.scenery"
            has_respawn_ref = Path(self.tags_dir, respawn_point).exists()
            
            camera = r"objects\multi\generic\mp_cinematic_camera.scenery"
            has_camera_ref = Path(self.tags_dir, camera).exists()

            initial_palette_index, added = tag.ensure_scenery_palette_reference(initial_spawn_point)
            if added:
                print("--- Added reference to initial spawn point tag")
            respawn_palette_index = -1
            if has_respawn_ref:
                respawn_palette_index, added = tag.ensure_scenery_palette_reference(respawn_point)
                if added:
                    print("--- Added reference to respawn point tag")
            camera_palette_index = -1
            if has_camera_ref:
                camera_palette_index, added = tag.ensure_scenery_palette_reference(camera)
                if added:
                    print("--- Added reference to camera tag")

            has_initial_spawns = tag.has_scenery_placement(initial_palette_index)
            has_respawns = has_respawn_ref and tag.has_scenery_placement(respawn_palette_index)
            has_camera = has_camera_ref and tag.has_scenery_placement(camera_palette_index)
                
            if has_initial_spawns and has_respawns and has_camera:
                print("--- Spawns validated")
            else:
                # Get valid positions from player starting points if possible
                # spawn_coordinates = x, y, z, yaw, pitch
                spawn_coordinates = tag.player_starting_transforms()
                if not spawn_coordinates:
                    spawn_coordinates.append(((0.0, 0.0, 0.0), (0.0, 0.0, 0.0)))
                    
                if not has_initial_spawns:
                    for co in spawn_coordinates:
                        tag.add_scenery_placement(initial_palette_index, co, utils.unique_id())
                    print("--- Added initial spawn points")
                        
                if has_respawn_ref and not has_respawns:
                    for co in spawn_coordinates:
                        tag.add_scenery_placement(respawn_palette_index, co, utils.unique_id())
                    print("--- Added respawn points")
                    
                if has_camera_ref and not has_camera:
                    # try:
                    blender_cameras = [ob for ob in self.context.view_layer.objects if ob.type == 'CAMERA']
                    if blender_cameras:
                        loc, rot, sca = utils.halo_loc_rot_sca(blender_cameras[0].matrix_world)
                        print(f"--- Added multiplayer camera from blender camera: {blender_cameras[0].name}")
                    else:
                        loc, rot, sca = utils.halo_loc_rot_sca(self.context.space_data.region_3d.view_matrix.inverted_safe())
                        print(f"--- Added multiplayer camera from blender viewport")
                    tag.add_scenery_placement(
                        camera_palette_index,
                        (tuple(loc), tuple(rot)),
                        utils.unique_id(),
                    )
                    # except:
                    #     pass
        
        if resources_valid:
            print(f"--- Scenario validated for {type_txt}")
                
    def texture_analysis(self):
        for zone_set in self.zone_sets:
            utils.run_tool(
                [
                    "faux_perform_texture_analysis",
                    str(self.scenario),
                    zone_set,
                    "true",
                    "false",
                ]
            )
            
    def wetness(self):
        print("--- Generating wet mask for all BSPs")
        tool_path = Path(utils.get_project_path(), "tool.exe")
        patcher = ToolPatcher(tool_path)
        tool_patches = patcher.reach_wetness_data(return_patches=True)

        utils.run_tool(["wet-mask-generate", str(self.scenario), "all"], force_tool=True, tool_patches=tool_patches)
    
    def imposters(self):
        print("\n--- Generating imposters. This will launch TagTest")
        farm = ImposterFarm(str(self.scenario.with_suffix(".scenario")))
        farm.launch_game(True)
        start = time.perf_counter()
        error = farm.process_imposter()
        if error:
            raise RuntimeError(error)
        end = time.perf_counter()
        print("\n-----------------------------------------------------------------------")
        print(f"Imposters generated in {utils.human_time(end - start, True)}")
        print("-----------------------------------------------------------------------")
    
    def cubemaps(self):
        print("\n--- Generating cubemaps. This will launch TagTest")
        farm = CubemapFarm(str(self.scenario.with_suffix(".scenario")))
        farm.ensure_cubemap_points()
        farm.launch_game()
        start = time.perf_counter()
        error = farm.write_cubemap_bitmaps()
        if error:
            raise RuntimeError(error)
        end = time.perf_counter()
        print("\n-----------------------------------------------------------------------")
        print(f"Cubemaps generated in {utils.human_time(end - start, True)}")
        print("-----------------------------------------------------------------------")
        
    def lightmap(self):
        export = utils.get_export_props()
        if self.game == 'halo1':
            bsps = self.bsps if export.lightmap_all_bsps else [export.lightmap_specific_bsp]
            run_halo1_lightmapper(str(self.scenario), bsps, export)
            return True
        result = run_lightmapper(
            self.game in CORINTH_GAMES,
            str(self.scenario),
            export.lightmap_quality,
            export.lightmap_quality_h4,
            export.lightmap_all_bsps,
            export.lightmap_specific_bsp,
            export.lightmap_region.name if utils.pointer_ob_valid(export.lightmap_region) else "",
            False,
            export.lightmap_threads,
            self.bsps)
        return not result.lightmap_failed
    
    def build_cache(self, event_level=None) -> bool:
        patches = ToolPatcher(Path(self.project_dir, "tool.exe")).cache_build_patches(self.game)
        try:
            utils.run_tool(
                cache_build_command(self.game, self.scenario, self.halo1_mode),
                event_level=event_level,
                force_tool=True,
                tool_patches=patches,
            )
        except Exception as error:
            utils.print_error(str(error))
            return False

        return self.map.exists()
    
    def build_mod(self):
        # Create MCC mods folder if needed
        if not self.mcc_mods.exists():
            self.mcc_mods.mkdir()
        
        # Update Mod Manifest if needed
        user_dir = Path(os.getenv('USERPROFILE'))
        if not (user_dir.is_absolute() and user_dir.exists()):
            return "Failed to find user profile directory"
        
        manifest = Path(user_dir, "AppData", "LocalLow", "MCC", "Config", "ModManifest.txt")
        mod_dir_txt = f"{self.mcc_mods}\n"
        if manifest.exists():
            with open(manifest, "r") as file:
                for line in file.readlines():
                    if line == mod_dir_txt:
                        break
                else:
                    with open(manifest, "a") as file:
                        file.write(mod_dir_txt)
            

        else:
            with open(manifest, "x") as file:
                file.write(mod_dir_txt)
                
        # Create mod folder
        if not self.mod_dir.exists():
            self.mod_dir.mkdir()
            
        # copy map file
        mod_maps_dir = Path(self.mod_dir, "maps")
        if not mod_maps_dir.exists():
            mod_maps_dir.mkdir()
        
        try:
            utils.copy_file(self.map, Path(mod_maps_dir, self.map.name))
        except:
            return "Failed to copy compiled .map file to mod folder. This .map file may be open in MCC"
                
        # Create JSON data
        # Mod info JSON
        mod_info = Path(self.mod_dir, "ModInfo.json")
        # Use existing guid if available
        existing_mod_info_guid = None
        steam_guid = None
        hosted_mod_ids = None
        if mod_info.exists():
            try:
                with open(mod_info, "r") as file:
                    jfile = json.load(file)
                    existing_mod_info_guid = jfile["ModIdentifier"]["ModGuid"]
                    hosted_mod_ids = jfile["ModIdentifier"].get("HostedModIds")
                    if hosted_mod_ids is not None:
                        steam_guid = hosted_mod_ids.get("SteamWorkshopId")
            except: ...
        
        # Write json data as dict
        if hosted_mod_ids is not None:
            id_info = {
                    "ModGuid": existing_mod_info_guid if existing_mod_info_guid is not None else str(uuid4()),
                    "HostedModIds": {"SteamWorkshopId": steam_guid}}
        else:
            id_info = {"ModGuid": existing_mod_info_guid if existing_mod_info_guid is not None else str(uuid4())}
        mod_info_dict = {
            "ModIdentifier": {
                **id_info
            },
            "ModVersion": {
                "Major": 0,
                "Minor": 0,
                "Patch": 0
            },
            "MinAppVersion": {
                "Major": 0,
                "Minor": 0,
                "Patch": 0
            },
            "MaxAppVersion": {
                "Major": 0,
                "Minor": 0,
                "Patch": 0
            },
            "Engine": self.game_engine,
            "Title": {
                "Neutral": self.mod_name.upper()
            },
            "InheritSharedFiles": "FromMCC",
            "ModContents": {
                "HasBackgroundVideos": False,
                "HasNameplates": False
            },
            "GameModContents": {
                "HasSharedFiles": False,
                "HasCampaign": self.scenario_type == ScenarioType.CAMPAIGN,
                "HasSpartanOps": False,
                "HasController": False
            }
        }
        
        match self.scenario_type:
            case ScenarioType.CAMPAIGN:
                campaign_info = Path(self.mod_dir, "CampaignInfo.json")
                
                existing_campaign_info_guid = None
                if campaign_info.exists():
                    try:
                        with open(campaign_info, "r") as file:
                            existing_campaign_info_guid = json.load(file)["CampaignGuid"]
                    except: ...
                    
                campaign_info_dict = {
                    "CampaignGuid": existing_campaign_info_guid if existing_campaign_info_guid is not None else str(uuid4()),
                    "Title": {
                        "Neutral": "test"
                    },
                    "CampaignMaps": [
                        f"campaign/{self.mod_name}.json"
                    ]
                }
                
                with open(campaign_info, "w") as file:
                    json.dump(campaign_info_dict, file, indent=4)
                
                campaign_dir = Path(self.mod_dir, "campaign")
                if not campaign_dir.exists():
                    campaign_dir.mkdir()
                    
                campaign_map_info = Path(campaign_dir, f"{self.mod_name}.json")
                
                existing_campaign_map_info_guid = None
                if campaign_map_info.exists():
                    try:
                        with open(campaign_map_info, "r") as file:
                            existing_campaign_map_info_guid = json.load(file)["MapGuid"]
                    except: ...
                    
                campaign_map_info_dict = {
                    "MapGuid": existing_campaign_map_info_guid if existing_campaign_map_info_guid is not None else str(uuid4()),
                    "ScenarioFile": str(self.scenario),
                    "Title": {
                        "Neutral": self.mod_name.upper()
                    },
                    "Description": {
                        "Neutral": f"Forged in Foundry at {time.strftime('%Y-%m-%d-%H:%M:%S')}"
                    },
                    "Images": {
                        "Large": r"images\large.png",
                        "Thumbnail": r"images\small.png",
                        "LoadingScreen": r"images\loading_screen.png",
                        "TopDown": r"images\top_down.png"
                    },
                    "Flags": [
                        "DisableSavedFilms"
                    ],
                    "InsertionPoints": [
                        {
                            "ZoneSetName": "",
                            "ZoneSetIndex": 0,
                            "Valid": True,
                            "Title": {
                                "Neutral": "ALPHA"
                            },
                            "Description": {
                                "Neutral": "Loads level with game_insertion_point set to 0"
                            },
                            "ODST": {},
                            "Thumbnail": r"images\rally_point_small.png"
                        },
                        {
                            "ZoneSetName": "",
                            "ZoneSetIndex": 1,
                            "Valid": True,
                            "Title": {
                                "Neutral": "BRAVO"
                            },
                            "Description": {
                                "Neutral": "Loads level with game_insertion_point set to 1"
                            },
                            "ODST": {},
                            "Thumbnail": r"images\rally_point_small.png"
                        },
                        {
                            "ZoneSetName": "",
                            "ZoneSetIndex": 2,
                            "Valid": True,
                            "Title": {
                                "Neutral": "CHARLIE"
                            },
                            "Description": {
                                "Neutral": "Loads level with game_insertion_point set to 2"
                            },
                            "ODST": {},
                            "Thumbnail": r"images\rally_point_small.png"
                        },
                        {
                            "ZoneSetName": "",
                            "ZoneSetIndex": 3,
                            "Valid": True,
                            "Title": {
                                "Neutral": "DELTA"
                            },
                            "Description": {
                                "Neutral": "Loads level with game_insertion_point set to 3"
                            },
                            "ODST": {},
                            "Thumbnail": r"images\rally_point_small.png"
                        },
                        {
                            "ZoneSetName": "",
                            "ZoneSetIndex": 4,
                            "Valid": True,
                            "Title": {
                                "Neutral": "ECHO"
                            },
                            "Description": {
                                "Neutral": "Loads level with game_insertion_point set to 4"
                            },
                            "ODST": {},
                            "Thumbnail": r"images\rally_point_small.png"
                        }
                    ],
                    "CampaignMapKind": "Default",
                    "CampaignMetagame": {
                        "IsNonScoring": False,
                        "MissionSegmentCount": 0,
                        "ParTimeInSeconds": 0.0,
                        "AverageTimeInSeconds": 0.0,
                        "MaxTimeInSeconds": 0.0
                    }
                }
                
                with open(campaign_map_info, "w") as file:
                    json.dump(campaign_map_info_dict, file, indent=4)
                
            case ScenarioType.MULTIPLAYER:
                mp_dir = Path(self.mod_dir, "multiplayer")
                if not mp_dir.exists():
                    mp_dir.mkdir()
                    
                mp_info = Path(mp_dir, f"{self.mod_name}.json")
                
                existing_mp_info_guid = None
                existing_mp_object_types = None
                if mp_info.exists():
                    try:
                        with open(mp_info, "r") as file:
                            fjson = json.load(file)
                            existing_mp_info_guid = fjson["MapGuid"]
                            existing_mp_object_types = fjson.get("ValidMultiplayerObjectTypes")
                    except: ...
                
                mp_info_dict = {
                        "MapGuid": existing_mp_info_guid if existing_mp_info_guid is not None else str(uuid4()),
                        "ScenarioFile": str(self.scenario),
                        "Title": {
                            "Neutral": self.mod_name.upper()
                        },
                        "Description": {
                            "Neutral": f"Forged in Foundry at {time.strftime('%Y-%m-%d-%H:%M:%S')}"
                        },
                        "Images": {
                            "Large": r"images\large.png",
                            "Thumbnail": r"images\small.png",
                            "LoadingScreen": r"images\loading_screen.png",
                            "TopDown": r"images\top_down.png"
                        },
                        "Flags": [
                            "DisableSavedFilms"
                        ],
                        "InsertionPoints": [],
                        "MaximumTeamsByGameCategory": {},
                    }
                
                if self.mp_object_types is not None:
                    mp_info_dict["ValidMultiplayerObjectTypes"] = self.mp_object_types
                elif existing_mp_object_types is not None:
                    mp_info_dict["ValidMultiplayerObjectTypes"] = existing_mp_object_types
                
                with open(mp_info, "w") as file:
                    json.dump(mp_info_dict, file, indent=4)
                    
                mod_info_dict["GameModContents"]["MultiplayerMaps"] = [str(mp_info.relative_to(self.mod_dir))]
                    
            case ScenarioType.FIREFIGHT:
                ff_dir = Path(self.mod_dir, "firefight")
                if not ff_dir.exists():
                    ff_dir.mkdir()
                    
                ff_info = Path(ff_dir, f"{self.mod_name}.json")
                
                existing_ff_info_guid = None
                if ff_info.exists():
                    try:
                        with open(ff_info, "r") as file:
                            existing_ff_info_guid = json.load(file)["MapGuid"]
                    except: ...
                
                ff_info_dict = {
                        "MapGuid": existing_ff_info_guid if existing_ff_info_guid is not None else str(uuid4()),
                        "ScenarioFile": str(self.scenario),
                        "Title": {
                            "Neutral": self.mod_name.upper()
                        },
                        "Description": {
                            "Neutral": f"Forged in Foundry at {time.strftime('%Y-%m-%d-%H:%M:%S')}"
                        },
                        "Images": {
                            "Large": r"images\large.png",
                            "Thumbnail": r"images\small.png",
                            "LoadingScreen": r"images\loading_screen.png",
                            "TopDown": r"images\top_down.png"
                        },
                        "Flags": [
                            "DisableSavedFilms"
                        ],
                        "InsertionPoints": [],
                    }
                
                with open(ff_info, "w") as file:
                    json.dump(ff_info_dict, file, indent=4)
                    
                mod_info_dict["GameModContents"]["FirefightMaps"] = [str(ff_info.relative_to(self.mod_dir))]
            
        with open(mod_info, "w") as file:
            json.dump(mod_info_dict, file, indent=4)
            
        # Add in MCC images
        images_dir = Path(self.mod_dir, "images")
        if not images_dir.exists():
            images_dir.mkdir()
            
        placeholder_images_dir = Path(utils.addon_root(), "mcc", "images")
        
        placeholder_large = Path(placeholder_images_dir, "large.png")
        placeholder_small = Path(placeholder_images_dir, "small.png")
        placeholder_loading_screen = Path(placeholder_images_dir, "loading_screen.png")
        placeholder_rally_point = Path(placeholder_images_dir, "rally_point_small.png")
        
        mod_large = Path(images_dir, "large.png")
        mod_small = Path(images_dir, "small.png")
        mod_loading_screen = Path(images_dir, "loading_screen.png")
        mod_rally_point = Path(images_dir, "rally_point_small.png")
        
        if placeholder_large.exists() and not mod_large.exists():
            utils.copy_file(placeholder_large, mod_large)
            
        if placeholder_small.exists() and not mod_small.exists():
            utils.copy_file(placeholder_small, mod_small)
            
        if placeholder_loading_screen.exists() and not mod_loading_screen.exists():
            utils.copy_file(placeholder_loading_screen, mod_loading_screen)
            
        if self.scenario_type == ScenarioType.CAMPAIGN and placeholder_rally_point.exists() and not mod_rally_point.exists():
            utils.copy_file(placeholder_rally_point, mod_rally_point)
    
    def generate_multiplayer_object_types(self):
        if self.game in LEGACY_GAMES:
            return
        gestalt = Path(self.project_dir, "reports", self.mod_name, f"{self.mod_name}.cache_file_resource_gestalt")
        if not gestalt.exists():
            utils.print_warning(f"Failed to find cache_file_resource_gestalt at [{gestalt}]. Unable to build multiplayer object types")
            return
        
        tag_gestalt = Path(self.tags_dir, f"{self.scenario}.cache_file_resource_gestalt")
        utils.copy_file(gestalt, tag_gestalt)
        relative_gestalt = tag_gestalt.relative_to(self.tags_dir).with_suffix("")
        output = "multiplayer_object_types.bin"
        bin_path = Path(self.project_dir, output)
        
        # remove .bin if it already exists
        if bin_path.exists():
            bin_path.unlink()
            
        try:
            utils.run_tool(
                [
                    "multiplayer-generate-scenario-object-type-bitvector",
                    str(self.scenario),
                    str(relative_gestalt),
                    output
                ]
                
            )
            print("")
        except:
            return utils.print_warning("Failed to build multiplayer object types")
        
        
        if bin_path.exists():
            with open(bin_path, "r+b") as f:
                binary_data = f.read()
            
            if len(binary_data) != 256:
                return utils.print_warning(f"{output} should be exactly 256 btyes, but was {len(binary_data)} bytes")
            
            valid_indices = []
            for byte_index, byte in enumerate(binary_data):
                for bit in range(8):
                    if (byte >> bit) & 1:
                        valid_indices.append(byte_index * 8 + bit)
                        
            if valid_indices:
                self.mp_object_types = valid_indices
                        
            bin_path.unlink()
            print("--- Successfully read valid multiplayer object types")
            
        else:
            return utils.print_warning("Failed to build multiplayer object types")
            
        
    
    def copy_sounds(self, custom_only: bool):
        if not self.profile.separate_sound_banks:
            return  # These cache workflows contain their compiled sound data.
        match self.game_engine:
            case "HaloReach":
                default_files = mcc_reach_sounds
                game_dir = "haloreach"
            case "Halo4":
                default_files = mcc_halo4_sounds
                game_dir = "halo4"
            case "Halo2A":
                default_files = mcc_halo2amp_sounds
                game_dir = "groundhog"
            case _:
                raise
                
        if self.game_engine == "HaloReach":
            mod_sound_dir = Path(self.mod_dir, game_dir, "fmod", "pc")
        else:
            mod_sound_dir = Path(self.mod_dir, game_dir, "sound", "pc")
        for root, dirs, files in os.walk(self.sound_dir):
            for file in files:
                full = Path(root, file)
                relative = full.relative_to(self.sound_dir)
                
                if not relative.suffix.lower() in {".info", ".fsb", ".pck"}:
                    continue
                
                if custom_only and str(relative).lower() in default_files:
                    continue
                
                mod_full = Path(mod_sound_dir, relative)
                
                if not mod_full.parent.exists():
                    mod_full.parent.mkdir(parents=True, exist_ok=True)
                
                utils.copy_file(full, mod_full)
                print(f"--- Copied {relative}")
    
class NWO_OT_OpenModFolder(bpy.types.Operator):
    bl_idname = "nwo.open_mod_folder"
    bl_label = "Open Mod Folder"
    bl_description = "Opens the mod folder for this asset"
    bl_options = {"UNDO"}
    
    @classmethod
    def poll(cls, context):
        
        if not utils.current_project_valid():
            return
        
        nwo = utils.get_scene_props()
        if not nwo.mod_name:
            return False
        path = Path(utils.get_project_path(), "MCC", nwo.mod_name)
        return path.exists()
    
    def execute(self, context):
        path = Path(utils.get_project_path(), "MCC", utils.get_scene_props().mod_name)
        os.startfile(path)
        return {'FINISHED'}
            
class NWO_OT_LaunchMCC(bpy.types.Operator):
    bl_idname = "nwo.launch_mcc"
    bl_label = "Launch MCC"
    bl_description = "Launches the Steam version of The Masterchief Collection provied you have this installed"
    bl_options = {"UNDO"}
    
    @classmethod
    def poll(cls, context):
        return utils.current_project_valid()
    
    def execute(self, context):
        os.startfile("steam://launch/976730/option2")
        time.sleep(5) # Give MCC a moment to launch to avoid the user double clicking the operator
        return {'FINISHED'}

class NWO_OT_CacheBuild(bpy.types.Operator):
    bl_idname = "nwo.cache_build"
    bl_label = "Build Cache File"
    bl_description = "Generates the cache file needed to load the map in MCC and optionally builds mod files"
    bl_options = {"UNDO"}

    halo1_mode: bpy.props.EnumProperty(name="Halo 1 Cache Mode", options=set(),
        items=[('classic', 'Classic', 'Classic graphics cache'), ('remastered', 'Remastered', 'Remastered graphics cache')], default='classic')
    
    filepath: bpy.props.StringProperty(
        name='Scenario Filepath',
        subtype='FILE_PATH',
        description="Path to the scenario tag file to generate a cache file (.map) from",
        options={"HIDDEN"},
    )
    
    filter_glob: bpy.props.StringProperty(
        default="*.scenario",
        options={"HIDDEN", "SKIP_SAVE"},
    )
    
    build_mod: bpy.props.BoolProperty(
        name="Create Mod",
        description="Create an MCC mod for this cache file",
        default=True,
    )
    
    launch_mcc: bpy.props.BoolProperty(
        name="Launch MCC",
        description="Launches MCC once the cache file and optional mod files have been built",
        options={'SKIP_SAVE'}
    )
    
    rexport_scenario: bpy.props.BoolProperty(
        name="Export Scenario",
        description="Exports this scenario using the current export settings. Will run regardless if the scenario doesn't exist in the tags folder",
        default=False,
    )
    
    rebuild_cache: bpy.props.BoolProperty(
        name="Rebuild Cache File",
        description="Rebuilds the compiled .map file even if it already exists. If the map file does not exist inside of your project /maps directory, this operator will create it regardless of whether rebuild_cache is set",
        default=True
    )
    
    event_level: bpy.props.EnumProperty(
        name="Event Level",
        description="Describes the level of error/warning event reporting to be output during exports. ",
        options=set(),
        default='DEFAULT',
        items=[
            ("DEFAULT", "Default Events", ""),
            ("LOG", "Log Events", "Errors & warnings are logged to a separate file instead of being shown in the Blender output. This file will be opened once Tool has finished executing if any warnings or errors were reported"),
            ("VERBOSE", "Verbose Events", ""),
            ("STATUS", "Status Events", ""),
            ("MESSAGE", "Message Events", ""),
            ("WARNING", "Warning Events", ""),
            ("ERROR", "Error Events", ""),
            ("CRITICAL", "Critical Events", ""),
            ("NONE", "No Events", "No errors or warnings are reported"),
        ]
    )
    
    texture_analysis: bpy.props.BoolProperty(
        name="Run Faux Texture Analysis",
        description="Runs the faux_perform_texture_analysis Tool command which is necessary for textures to display correctly in MCC",
        default=True,
    )
    
    cubemap_farm: bpy.props.BoolProperty(
        name="Build Cubemaps",
        description="Runs the cubemap farm tool",
        default=False,
    )
    
    imposter_farm: bpy.props.BoolProperty(
        name="Build Instance Imposters",
        description="Runs the imposter farm tool",
        default=False,
    )
    
    wetness_farm: bpy.props.BoolProperty(
        name="Generate Wetness Data",
        description="Generates wetness data for all BSPs",
        default=False,
    )
    
    lightmap: bpy.props.BoolProperty(
        name="Lightmap",
        description="Lightmaps the scenario prior to building the cache file",
    )
    
    validate_multiplayer: bpy.props.BoolProperty(
        name="Validate Multiplayer",
        description="If this is a multiplayer scenario, ensures scenario tag settings for multiplayer are set up correctly for loading in MCC. This will also regenerate the multiplayer_object_types.bin file",
        default=True,
    )
    
    sounds: bpy.props.EnumProperty(
        name="Sounds",
        description="Sound files to include in mod directory. Sound files (fsb/pck) must exist in the sound folder of your project",
        items=[
            ('NONE', "Don't Copy Sounds", "Sound files are not copied to the mod folder. The mod will use the existing sound files in MCC"),
            ('CUSTOM', "Copy Custom Sounds", "Copies custom sound files to the mod folder. Custom sound files are defined as files whos name do not match any of the existing sound files that come with MCC. For example a MCC .FSB file with new sounds appended to it would not be copied over"),
            ('ALL', "Copy All Sounds", "All sounds files in this project are copied over to the mod folder")
        ]
    )

    @classmethod
    def poll(cls, context):
        return utils.current_project_valid() and not utils.validate_ek()

    def execute(self, context):
        relative_path = Path(utils.relative_path(self.filepath))
        full_path = Path(utils.get_tags_path(), relative_path)
        force_asset_export = False
        own_asset = relative_path.with_suffix("").name == utils.get_asset_name()
        if not full_path.exists():
            if own_asset:
                force_asset_export = True
                print("--- Asset scenario does not exist, exporting")
            else:
                self.report({'WARNING'}, f"Specified scenario file does not exist: {full_path}")
                return {'CANCELLED'}
        
        scene_nwo_export = utils.get_export_props()
        utils.clear_output()
        if scene_nwo_export.show_output:
            utils.show_output()
        

        reexport = force_asset_export or (self.rexport_scenario and own_asset)
        return foundry_output.OutputOperation("Cache Build").run(
            self._build, context, relative_path, full_path, own_asset, reexport)

    def _build(self, context, relative_path, full_path, own_asset, reexport):
        scene_nwo = utils.get_scene_props()
        scene_nwo_export = utils.get_export_props()
        print("►►► CACHE BUILDER ◄◄◄")
        preparation_end = 0.24 if reexport else 0.05
        try:
            if reexport:
                foundry_output.operation_stage("Exporting scenario", 0.02, 0.22)
                if bpy.ops.nwo.export_scene.poll():
                    with foundry_output.operation_range(0.02, 0.22):
                        result = bpy.ops.nwo.export_scene(for_cache_build=True)
                    if result != {'FINISHED'}:
                        self.report({'ERROR'}, 'Scenario export failed; cache compilation stopped')
                        return {'CANCELLED'}
                else:
                    self.report({'ERROR'}, 'Unable to export the scenario; cache compilation stopped')
                    return {'CANCELLED'}

            if not full_path.exists():
                self.report({'WARNING'}, f"Scenario file does not exist: {full_path}")
                return {'CANCELLED'}
            
            foundry_output.operation_stage("Preparing scenario", preparation_end - 0.02, preparation_end)
            builder = CacheBuilder(relative_path, context, self.validate_multiplayer, own_asset, self.halo1_mode)
            wetness = self.wetness_farm and utils.supports_game_feature('wetness')
            imposters = self.imposter_farm and utils.supports_game_feature('imposter_farm')
            cubemaps = self.cubemap_farm and utils.supports_game_feature('cubemap_farm')
            texture_analysis = utils.is_corinth(context) and self.texture_analysis
            build_cache = self.rebuild_cache or not builder.map.exists()
            sounds = self.sounds if builder.profile.separate_sound_banks else 'NONE'
            # Reserve more of the bar for lightmapping and map compilation.
            weights = (
                ("Generating wetness", 8 if wetness else 0),
                ("Lightmapping", 55 if self.lightmap else 0),
                ("Generating imposters", 25 if imposters else 0),
                ("Generating cubemaps", 20 if cubemaps else 0),
                ("Analysing textures", 10 if texture_analysis else 0),
                ("Building cache file", 40 if build_cache else 0),
                ("Generating multiplayer object types", 5 if builder.do_mp_validation else 0),
                ("Building MCC mod files", 10 if self.build_mod else 0),
                ("Copying sounds", 10 if sounds != 'NONE' else 0),
                ("Launching MCC", 1 if self.launch_mcc else 0),
            )
            total_weight = sum(weight for _, weight in weights)
            bounds = {}
            position = preparation_end
            for name, weight in weights:
                if weight:
                    end = position + (0.98 - preparation_end) * weight / total_weight
                    bounds[name] = position, end
                    position = end

            def stage(name):
                foundry_output.operation_stage(name, *bounds[name])

            if wetness:
                stage("Generating wetness")
                builder.wetness()

            if self.lightmap:
                if not scene_nwo_export.lightmap_all_bsps and scene_nwo_export.lightmap_specific_bsp not in builder.bsps:
                    utils.print_error(f"Skipping Lightmap. Specified BSP [{scene_nwo_export.lightmap_specific_bsp}] does not exist in the scenario tag: {builder.scenario.with_suffix('.scenario')}")
                else:
                    stage("Lightmapping")
                    if not builder.lightmap():
                        self.report({'ERROR'}, 'Lightmapping failed; cache compilation stopped')
                        return {'CANCELLED'}
                    
            if imposters:
                stage("Generating imposters")
                with foundry_output.operation_range(*bounds["Generating imposters"]):
                    builder.imposters()

            if cubemaps:
                stage("Generating cubemaps")
                builder.cubemaps()

            if texture_analysis:
                stage("Analysing textures")
                print("\n\nFaux Texture Analysis")
                print("-----------------------------------------------------------------------\n")
                builder.texture_analysis()
                
            if build_cache:
                stage("Building cache file")
                print("\n\nBuilding Cache File")
                print("-----------------------------------------------------------------------\n")
                if not builder.build_cache(self.event_level if self.event_level != 'DEFAULT' else None):
                    utils.print_error("\nCache Build Failed")
                    self.report({'WARNING'}, "Failed to build .map file for scenario")
                    return {'CANCELLED'}
            
            if builder.do_mp_validation and builder.map.exists():
                stage("Generating multiplayer object types")
                print("\n\nGenerating Multiplayer Object Types")
                print("-----------------------------------------------------------------------\n")
                builder.generate_multiplayer_object_types()
            
            if self.build_mod:
                if builder.game_engine is None:
                    utils.print_error("Failed to determine game engine")
                    self.report({'WARNING'}, "Failed to determine game engine")
                    return {'CANCELLED'}
                
                stage("Building MCC mod files")
                print("\n\nBuilding MCC Mod Files")
                print("-----------------------------------------------------------------------\n")
                report = builder.build_mod()
                if report is not None:
                    utils.print_error(report)
                    self.report({'WARNING'}, report)
                    return {'CANCELLED'}
                
                print(f"Mod files generated and saved to: {builder.mod_dir}")
                
                scene_nwo.mod_name = builder.mod_name
                
            match sounds:
                case 'CUSTOM':
                    stage("Copying sounds")
                    print("\n\nCopying Custom Sounds")
                    print("-----------------------------------------------------------------------\n")
                    builder.copy_sounds(True)
                case 'ALL':
                    stage("Copying sounds")
                    print("\n\nCopying All Sounds")
                    print("-----------------------------------------------------------------------\n")
                    builder.copy_sounds(False)
                
            if self.launch_mcc:
                stage("Launching MCC")
                print("Launching MCC...")
                os.startfile("steam://launch/976730/option2")
            
            self.report({'INFO'}, "Cache Build Successful")
        
        except (OSError, ValueError, RuntimeError, CalledProcessError) as error:
            self.report({'ERROR'}, f'Cache build failed: {error}')
            return {'CANCELLED'}
            
        return {"FINISHED"}
    
    def invoke(self, context, event):
        start_path = self.filepath.lower()
        tag_dir = utils.get_tags_path()
        scene_nwo = utils.get_scene_props()
        self.filepath = tag_dir + os.sep
        if scene_nwo.asset_type == 'scenario':
            asset_path = utils.get_asset_path_full(True)
            if asset_path:
                path = Path(asset_path, f"{utils.get_asset_name()}.scenario")
                if not path.parent.exists():
                    path.parent.mkdir(parents=True)
                self.filepath = str(path)
        elif scene_nwo.asset_type == 'cinematic' and scene_nwo.cinematic_scenario:
            cin_scenario = Path(tag_dir, utils.relative_path(scene_nwo.cinematic_scenario))
            if cin_scenario.exists():
                self.filepath = str(cin_scenario)
                
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}
    
    def draw(self, context):
        corinth = utils.is_corinth(context)
        game = utils.get_game(use_external=False)
        layout = self.layout
        layout.scale_y = 1.5
        layout.prop(self, "event_level", text="")
        if CACHE_PROFILES[game].separate_sound_banks:
            layout.prop(self, "sounds", text="")
        if game == 'halo1':
            layout.prop(self, 'halo1_mode')
        layout.prop(self, "rebuild_cache")
        layout.prop(self, "build_mod")
        layout.prop(self, "validate_multiplayer", text='Check Player Starts' if game in LEGACY_GAMES else 'Validate Multiplayer')
        if corinth:
            layout.prop(self, "texture_analysis")
        elif utils.supports_game_feature('wetness'):
            layout.prop(self, "wetness_farm")
        
        if utils.supports_game_feature('imposter_farm'):
            layout.prop(self, "imposter_farm")
        if utils.supports_game_feature('cubemap_farm'):
            layout.prop(self, "cubemap_farm")
        layout.prop(self, "launch_mcc")
        if utils.get_scene_props().asset_type == 'scenario':
            layout.prop(self, "rexport_scenario")
        layout.prop(self, "lightmap")
        if self.lightmap:
            export = utils.get_export_props()
            if game == 'halo1':
                from ..ui.bar import draw_halo1_lightmap_settings
                draw_halo1_lightmap_settings(layout, export)
            elif corinth:
                layout.prop(export, "lightmap_quality_h4")
            else:
                layout.prop(export, "lightmap_quality")
            if not export.lightmap_all_bsps:
                layout.prop(export, "lightmap_specific_bsp")
            layout.prop(export, "lightmap_all_bsps")
            if not corinth and game != 'halo1':
                layout.prop(export, "lightmap_threads")
