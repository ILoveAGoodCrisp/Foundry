

import bpy

from .. import features
from ..legacy.biped_controller import NWO_OT_AddBipedController

from .decorator_exporter import NWO_OT_DecoratorCloudToInstances, NWO_OT_ExportDecorators, NWO_OT_GetDecoratorTypes
from .decorator_cloud import NWO_OT_CreateDecoratorCloud
from .airprobe_exporter import NWO_OT_ExportAirprobes
from .scenario.metadata import NWO_OT_ExportScenarioMetadata
from .scenario.structure_metadata import NWO_OT_ExportStructureMetadata
from .decal_exporter import NWO_OT_ExportDecals
from .scenario.cubemaps import NWO_OT_AddCubemapPoint
from .scenario.objects import NWO_OT_RefreshScenarioObjects, NWO_OT_SelectChildScenario, NWO_OT_GetScenarioAirprobes, NWO_OT_ResetScenarioObjectID
from .scenario.object_authoring import classes as scenario_object_authoring_classes
from .scenario.node_poses import NWO_OT_ScenarioNodePose, NWO_PT_ScenarioNodePose

from .scenario.wetness_build import NWO_OT_GenerateWetnessData
from .scenario.decal_export import NWO_OT_ExportHalo1DecalPlacements

from .animation.transforms_lock import NWO_OT_LockChildBoneLocation, NWO_OT_LockChildBoneRotation, NWO_OT_LockChildBoneScale

from .refresh_cinematic_controls import NWO_OT_RefreshCinematicControls

from .cache_builder import NWO_OT_CacheBuild, NWO_OT_LaunchMCC, NWO_OT_OpenModFolder
from .megalo import NWO_OT_BuildMegaloVariants, NWO_OT_SelectMegaloVariant
from .collection_manager import NWO_CollectionManager_Create, NWO_CollectionManager_CreateMove
from .append_grid_materials import NWO_OT_AppendGridMaterials
from .shader_duplicate import NWO_OT_ShaderDuplicate
from .camera_sync import NWO_OT_CameraSync
from .prefab_exporter import NWO_OT_ExportPrefabs
from .light_exporter import NWO_OT_ExportLights
from .asset_creator import NWO_OT_NewAsset, NWO_OT_AssetWizardBrowse
from .asset_creator_legacy import NWO_OT_NewAssetLegacy
from .asset_template import NWO_OT_AssetWizardTagBrowse, NWO_OT_AssetWizardTagSearch
from .asset_types import NWO_MT_AssetType, NWO_OT_SetAssetType
from .animation.rename_importer import NWO_OT_RenameImporter
from .animation.fcurve_transfer import NWO_OT_MovementDataToPedestal
from .animation.composites import NWO_OT_AnimationBlendAxisAdd, NWO_OT_AnimationBlendAxisMove, NWO_OT_AnimationBlendAxisRemove, NWO_OT_AnimationDeadZoneAdd, NWO_OT_AnimationDeadZoneMove, NWO_OT_AnimationDeadZoneRemove, NWO_OT_AnimationGroupAdd, NWO_OT_AnimationGroupMove, NWO_OT_AnimationGroupRemove, NWO_OT_AnimationLeafAdd, NWO_OT_AnimationLeafMove, NWO_OT_AnimationLeafRemove, NWO_OT_AnimationPhaseSetAdd, NWO_OT_AnimationPhaseSetMove, NWO_OT_AnimationPhaseSetRemove, NWO_UL_AnimationBlendAxis, NWO_UL_AnimationDeadZone, NWO_UL_AnimationGroup, NWO_UL_AnimationLeaf, NWO_UL_AnimationPhaseSet
from .animation.copy import NWO_OT_AnimationCopyAdd, NWO_OT_AnimationCopyMove, NWO_OT_AnimationCopyRemove, NWO_UL_AnimationCopies
from .animation.play_game_animation import NWO_OT_AnimationNameSearch, NWO_OT_CopyGameAnimation
from .animation import current_preview
from .animation.preview import (
    NWO_OT_BrowsePreviewAnimationGraph, NWO_OT_LoadAnimationSyncParticipant,
    NWO_OT_LoadAnimationVehicle, NWO_OT_LoadAnimationWeapon, NWO_OT_PreviewAnimation,
)
from .scenario.lightmap import NWO_OT_Lightmap, NWO_OT_LightmapScenario, NWO_OT_LightmapScenarioSettings
from .scenario import lightmap_charts
from .tag_templates import NWO_OT_LoadTemplate, NWO_OT_TemplateProject
from .cubemap import NWO_OT_Cubemap
from .scale_models import NWO_OT_AddScaleModel
from .sky_gen import NWO_OT_SkyGenerate
from .animation.automate_pose_overlay import NWO_OT_GeneratePoses, NWO_OT_ConvertLegacyPoseOverlays
from .animation.generate_blend_screen_poses import NWO_OT_GenerateBlendScreenPoses
from .animation.generate_aim_look_overlays import NWO_OT_GenerateAimLookOverlays
from .animation.overlay_groups import NWO_OT_PreviewOverlayGroups
from .animation.generate_frames import NWO_OT_GenerateFrames
from .rigging.convert_to_halo_rig import NWO_OT_ConvertToHaloRig
from .rigging.apply_transforms import NWO_OT_ApplyArmatureTransforms
from .rigging.animator import classes as control_rig_animator_classes
from .rigging.create_rig import NWO_OT_AddRig, NWO_OT_BakeIKControl, NWO_OT_BakeToControl, NWO_OT_BuildControlRig, NWO_OT_ClearControlRig, NWO_OT_ClearControlRigKeyframes, NWO_OT_ClearPoseControlKeyframes, NWO_OT_InvertAimControl, NWO_OT_InvertControlRig, NWO_OT_KeyframeControlRigSettings, NWO_OT_SelectArmature
from .rigging.validation import NWO_AddPoseBones, NWO_FixArmatureTransforms, NWO_FixPoseBones, NWO_FixRootBone, NWO_ValidateRig,NWO_OT_AddAimDisplay
from .scene_scaler import NWO_ScaleScene, NWO_TransformSelected
from .append_foundry_materials import NWO_AppendFoundryMaterials
from .find_foundry_shader_nodes import NWO_OT_FindFoundryShaderNodes
from .auto_seam import NWO_AutoSeam
from .stitch_instance_geometry import NWO_OT_StitchInstanceGeometry
from .clear_duplicate_materials import NWO_ClearShaderPaths, NWO_StompMaterials
from .export_bitmaps import NWO_ExportBitmapsSingle, NWO_OT_ReloadImages
from .importer import NWO_FH_Import, NWO_FH_ImportCollision, NWO_FH_ImportGR2, NWO_FH_ImportSidecar, NWO_FH_ImportAI, NWO_FH_ImportCinematic, NWO_FH_ImportBitmapAsImage, NWO_FH_ImportBitmapAsNode, NWO_FH_ImportShaderAsMaterial, NWO_Import, NWO_ImportGameInstanceTag, NWO_OT_ConvertScene, NWO_OT_ImportBitmap, NWO_OT_ImportFromDrop, NWO_OT_ImportShader, NWO_OT_InstancerToInstance
from .first_person_weapon import NWO_OT_AddFirstPersonWeapon, NWO_OT_ChangeFirstPersonWeapon
from .import_mesh import NWO_OT_MakeMeshesEditable
from .wrinkle_tension import NWO_OT_SetupWrinkleTension
from .physics_preview import (
    NWO_OT_PreviewPhysics, NWO_OT_ResetPhysicsJoint, NWO_OT_RestartPhysicsPreview, NWO_OT_ClearPhysicsPreview,
)
from .mesh_to_marker import NWO_MeshToMarker
from .set_sky_permutation_index import (NWO_ScenarioSkyAdd, NWO_ScenarioSkyImport, NWO_ScenarioSkyMove,
                                        NWO_ScenarioSkyRemove, NWO_ScenarioSkyRemoveImported, NWO_ScenarioSkiesUpdate,
                                        NWO_SetDefaultSky, NWO_SetSky, NWO_UL_ScenarioSkies)
from .sets_manager import NWO_BSPContextMenu, NWO_BSPInfo, NWO_BSPSetLightmapRes, NWO_FaceRegionAdd, NWO_FaceRegionAssignSingle, NWO_MaterialRegionAssignSingle, NWO_ModelVariantViewerNameItem, NWO_ModelVariantViewerRegion, NWO_OT_HideObjectType, NWO_OT_ModelVariantViewer, NWO_PermutationAdd, NWO_PermutationAssign, NWO_PermutationAssignSingle, NWO_PermutationHide, NWO_PermutationHideSelect, NWO_PermutationMove, NWO_PermutationRemove, NWO_PermutationRename, NWO_PermutationSelect, NWO_RegionAdd, NWO_RegionAssign, NWO_RegionAssignSingle, NWO_RegionHide, NWO_RegionHideSelect, NWO_RegionMove, NWO_RegionRemove, NWO_RegionRename, NWO_RegionSelect, NWO_SeamAssignSingle, NWO_UpdateSets
from .shader_farm import NWO_FarmShaders
from .shader_finder import NWO_ShaderFinder_Find, NWO_ShaderFinder_FindSingle
from .shader_reader import NWO_OT_BuildShaderTemplates, NWO_OT_ShaderToNodesBulk, NWO_ShaderToNodes
from .shader_to_material import NWO_OT_ShaderToMaterial
from .material_convert import NWO_OT_ConvertMaterialGame, NWO_OT_MaterialConversionReport
from .get_model_variants import NWO_GetModelVariants, NWO_OT_GetCinematicModelVariants, NWO_OT_GetModelMarkers, NWO_OT_GetModelMarkersForEvent
from .get_zone_sets import NWO_GetZoneSets
from .get_tag_list import NWO_GetTagsList, NWO_MT_ShaderTags, NWO_TagExplore
from .halo_launcher import NWO_HaloLauncher_Data, NWO_HaloLauncher_Foundation, NWO_HaloLauncher_Granny, NWO_HaloLauncher_Sapien, NWO_HaloLauncher_TagTest, NWO_HaloLauncher_Tags, NWO_OpenFoundationTag
from .shader_builder import NWO_ListMaterialShaders, NWO_Shader_BuildSingle, NWO_ShaderPropertiesGroup
from .halo_launcher import NWO_HaloLauncherPropertiesGroup, NWO_MaterialGirl
from .imposter_farm import NWO_ImposterBSP, NWO_OT_InstanceImposterGenerate
from .object_imposter import NWO_OT_ObjectImposterGenerate
from .report_missing_sounds import NWO_OT_ReportMissingSounds
from .file_split import NWO_OT_FileAggregate, NWO_OT_FileSplit, NWO_OT_OpenLinkedCollection
from .reference_layers import classes as reference_layer_classes
from .linked_files import classes as linked_file_classes
from .barebones_model_format import NWO_OT_ExportBMF
from .new_user_debug import NWO_OT_DebugNewUserExperience, restore_new_user_debug

is_blender_startup = True

# import Tool Operators
from .instance_proxies import NWO_ProxyInstanceNew, NWO_ProxyInstanceCancel, NWO_ProxyInstanceEdit, NWO_ProxyInstanceDelete, NWO_ProxyInstancePhysicsClear, NWO_ProxyInstanceCopyToSelected

#######################################
# NEW TOOL UI

from .halo_join import NWO_JoinHalo

#######################################
# HALO MANAGER TOOL


#######################################
# HALO EXPORT TOOL


#######################################
# PROPERTIES MANAGER TOOL

classes = (
    NWO_OT_PreviewPhysics,
    NWO_OT_ResetPhysicsJoint,
    NWO_OT_RestartPhysicsPreview,
    NWO_OT_ClearPhysicsPreview,
    NWO_OT_SetupWrinkleTension,
    NWO_OT_SetAssetType,
    NWO_MT_AssetType,
    NWO_OT_DebugNewUserExperience,
    NWO_HaloLauncherPropertiesGroup,
    NWO_ModelVariantViewerNameItem,
    NWO_ModelVariantViewerRegion,
    NWO_RegionAdd,
    NWO_FaceRegionAdd,
    NWO_RegionRemove,
    NWO_RegionMove,
    NWO_RegionAssignSingle,
    NWO_FaceRegionAssignSingle,
    NWO_MaterialRegionAssignSingle,
    NWO_RegionAssign,
    NWO_RegionSelect,
    NWO_RegionRename,
    NWO_RegionHide,
    NWO_RegionHideSelect,
    NWO_PermutationAdd,
    NWO_PermutationRemove,
    NWO_PermutationMove,
    NWO_PermutationAssignSingle,
    NWO_PermutationAssign,
    NWO_PermutationSelect,
    NWO_PermutationRename,
    NWO_PermutationHide,
    NWO_PermutationHideSelect,
    NWO_OT_ModelVariantViewer,
    NWO_OT_HideObjectType,
    NWO_SeamAssignSingle,
    NWO_MaterialGirl,
    NWO_OpenFoundationTag,
    NWO_HaloLauncher_Foundation,
    NWO_HaloLauncher_Data,
    NWO_HaloLauncher_Tags,
    NWO_HaloLauncher_Sapien,
    NWO_HaloLauncher_TagTest,
    NWO_HaloLauncher_Granny,
    NWO_ExportBitmapsSingle,
    NWO_OT_ReloadImages,
    NWO_GetModelVariants,
    NWO_OT_GetCinematicModelVariants,
    NWO_OT_GetModelMarkers,
    NWO_OT_GetModelMarkersForEvent,
    NWO_GetZoneSets,
    NWO_GetTagsList,
    NWO_MT_ShaderTags,
    NWO_TagExplore,
    NWO_ProxyInstanceCancel,
    NWO_ProxyInstanceDelete,
    NWO_ProxyInstancePhysicsClear,
    NWO_ProxyInstanceCopyToSelected,
    NWO_ProxyInstanceEdit,
    NWO_ProxyInstanceNew,
    NWO_CollectionManager_CreateMove,
    NWO_CollectionManager_Create,
    NWO_AutoSeam,
    NWO_OT_StitchInstanceGeometry,
    NWO_ShaderFinder_FindSingle,
    NWO_ShaderFinder_Find,
    NWO_OT_AddRig,
    NWO_OT_AddBipedController,
    NWO_OT_InvertAimControl,
    NWO_OT_BakeToControl,
    NWO_OT_BakeIKControl,
    *control_rig_animator_classes,
    NWO_OT_KeyframeControlRigSettings,
    NWO_OT_ClearControlRigKeyframes,
    NWO_OT_ClearPoseControlKeyframes,
    NWO_OT_BuildControlRig,
    NWO_OT_ClearControlRig,
    NWO_OT_InvertControlRig,
    NWO_OT_SelectArmature,
    NWO_ListMaterialShaders,
    NWO_Shader_BuildSingle,
    NWO_ShaderPropertiesGroup,
    NWO_OT_AddScaleModel,
    NWO_JoinHalo,
    NWO_OT_MakeMeshesEditable,
    NWO_FarmShaders,
    NWO_AddPoseBones,
    NWO_OT_AddAimDisplay,
    NWO_ValidateRig,
    NWO_FixRootBone,
    NWO_FixPoseBones,
    NWO_FixArmatureTransforms,
    NWO_OT_ApplyArmatureTransforms,
    NWO_OT_GeneratePoses,
    NWO_OT_GenerateBlendScreenPoses,
    NWO_OT_ConvertLegacyPoseOverlays,
    NWO_OT_GenerateAimLookOverlays,
    NWO_OT_GenerateFrames,
    NWO_ImportGameInstanceTag,
    NWO_OT_AddFirstPersonWeapon,
    NWO_OT_ChangeFirstPersonWeapon,
    NWO_MeshToMarker,
    NWO_StompMaterials,
    NWO_Import,
    NWO_OT_ImportFromDrop,
    NWO_FH_Import,
    NWO_FH_ImportCollision,
    NWO_FH_ImportGR2,
    NWO_FH_ImportSidecar,
    NWO_FH_ImportAI,
    NWO_FH_ImportCinematic,
    NWO_OT_ImportBitmap,
    NWO_FH_ImportBitmapAsImage,
    NWO_FH_ImportBitmapAsNode,
    NWO_OT_ConvertScene,
    NWO_SetDefaultSky,
    NWO_SetSky,
    NWO_UL_ScenarioSkies,
    NWO_ScenarioSkyAdd,
    NWO_ScenarioSkyRemove,
    NWO_ScenarioSkyMove,
    NWO_ScenarioSkyImport,
    NWO_ScenarioSkyRemoveImported,
    NWO_ScenarioSkiesUpdate,
    NWO_BSPContextMenu,
    NWO_BSPInfo,
    NWO_BSPSetLightmapRes,
    NWO_ShaderToNodes,
    NWO_OT_BuildShaderTemplates,
    NWO_OT_ShaderToMaterial,
    NWO_OT_ConvertMaterialGame,
    NWO_OT_MaterialConversionReport,
    NWO_OT_ShaderToNodesBulk,
    NWO_AppendFoundryMaterials,
    NWO_OT_FindFoundryShaderNodes,
    NWO_ClearShaderPaths,
    NWO_UpdateSets,
    NWO_ScaleScene,
    NWO_TransformSelected,
    NWO_OT_ConvertToHaloRig,
    NWO_OT_Cubemap,
    NWO_OT_SkyGenerate,
    NWO_OT_LoadTemplate,
    NWO_OT_TemplateProject,
    # NWO_OT_RemoveExistingZoneSets,
    # NWO_OT_ZoneSetMove,
    # NWO_OT_ZoneSetRemove,
    # NWO_OT_ZoneSetAdd,
    # NWO_UL_ZoneSets,
    NWO_OT_Lightmap,
    NWO_OT_LightmapScenario,
    NWO_OT_LightmapScenarioSettings,
    *lightmap_charts.classes,
    NWO_UL_AnimationCopies,
    NWO_OT_AnimationCopyAdd,
    NWO_OT_PreviewOverlayGroups,
    NWO_OT_AnimationCopyRemove,
    NWO_OT_AnimationCopyMove,
    NWO_UL_AnimationBlendAxis,
    NWO_OT_AnimationBlendAxisAdd,
    NWO_OT_AnimationBlendAxisRemove,
    NWO_OT_AnimationBlendAxisMove,
    NWO_UL_AnimationDeadZone,
    NWO_OT_AnimationDeadZoneAdd,
    NWO_OT_AnimationDeadZoneRemove,
    NWO_OT_AnimationDeadZoneMove,
    NWO_UL_AnimationGroup,
    NWO_OT_AnimationGroupAdd,
    NWO_OT_AnimationGroupRemove,
    NWO_OT_AnimationGroupMove,
    NWO_UL_AnimationPhaseSet,
    NWO_OT_AnimationPhaseSetAdd,
    NWO_OT_AnimationPhaseSetRemove,
    NWO_OT_AnimationPhaseSetMove,
    NWO_UL_AnimationLeaf,
    NWO_OT_AnimationLeafAdd,
    NWO_OT_AnimationLeafRemove,
    NWO_OT_AnimationLeafMove,
    # NWO_OT_FcurveTransfer,
    NWO_OT_MovementDataToPedestal,
    NWO_OT_RenameImporter,
    NWO_OT_NewAsset,
    NWO_OT_NewAssetLegacy,
    NWO_OT_AssetWizardBrowse,
    NWO_OT_AssetWizardTagBrowse,
    NWO_OT_AssetWizardTagSearch,
    NWO_OT_ExportLights,
    NWO_OT_ExportPrefabs,
    NWO_OT_CameraSync,
    NWO_OT_ShaderDuplicate,
    NWO_OT_AppendGridMaterials,
    NWO_OT_CacheBuild,
    NWO_OT_BuildMegaloVariants,
    NWO_OT_SelectMegaloVariant,
    NWO_OT_LaunchMCC,
    NWO_OT_OpenModFolder,
    NWO_OT_RefreshCinematicControls,
    # NWO_OT_NewChildAsset,
    NWO_OT_ImportShader,
    NWO_FH_ImportShaderAsMaterial,
    NWO_OT_AnimationNameSearch,
    NWO_OT_BrowsePreviewAnimationGraph,
    NWO_OT_PreviewAnimation,
    NWO_OT_LoadAnimationSyncParticipant,
    NWO_OT_LoadAnimationVehicle,
    NWO_OT_LoadAnimationWeapon,
    NWO_OT_CopyGameAnimation,
    NWO_OT_LockChildBoneLocation,
    NWO_OT_LockChildBoneRotation,
    NWO_OT_LockChildBoneScale,
    NWO_ImposterBSP,
    NWO_OT_InstanceImposterGenerate,
    NWO_OT_ObjectImposterGenerate,
    NWO_OT_ReportMissingSounds,
    NWO_OT_FileSplit,
    NWO_OT_OpenLinkedCollection,
    NWO_OT_FileAggregate,
    *reference_layer_classes,
    *linked_file_classes,
    NWO_OT_GenerateWetnessData,
    NWO_OT_ExportHalo1DecalPlacements,
    NWO_OT_ExportDecorators,
    NWO_OT_ExportScenarioMetadata,
    NWO_OT_ExportStructureMetadata,
    NWO_OT_ExportAirprobes,
    NWO_OT_ExportDecals,
    NWO_OT_AddCubemapPoint,
    NWO_OT_RefreshScenarioObjects,
    NWO_OT_ResetScenarioObjectID,
    *scenario_object_authoring_classes,
    NWO_OT_ScenarioNodePose, NWO_PT_ScenarioNodePose,
    NWO_OT_GetScenarioAirprobes,
    NWO_OT_SelectChildScenario,
    NWO_OT_GetDecoratorTypes,
    NWO_OT_DecoratorCloudToInstances,
    NWO_OT_CreateDecoratorCloud,
    NWO_OT_InstancerToInstance,
    NWO_OT_ExportBMF,
)

if features.MANTINI_STANDALONE:
    from .mantini_launcher import NWO_OT_LaunchMantini

    classes += (NWO_OT_LaunchMantini,)

def register():
    current_preview.register()
    for cls in classes:
        bpy.utils.register_class(cls)
    lightmap_charts.register()
    from . import tagtest_profiles
    tagtest_profiles.register()
    from .asset_wizard_ui import register as register_asset_wizard
    register_asset_wizard()
    from . import haloscript
    haloscript.register()
    from .scenario import ai, objectives, scenario_save, trigger_volumes, devices
    devices.register()
    ai.register()
    trigger_volumes.register()
    scenario_save.register()
    objectives.register()
    from . import game_view
    game_view.register()
    from .texture_paint import ui as texture_paint_ui
    texture_paint_ui.register()
        
    bpy.types.Scene.nwo_shader_build = bpy.props.PointerProperty(
        type=NWO_ShaderPropertiesGroup,
        name="Halo Shader Export",
        description="",
    )
    
    bpy.types.Scene.nwo_halo_launcher = bpy.props.PointerProperty(
        type=NWO_HaloLauncherPropertiesGroup,
        name="Halo Launcher",
        description="Launches stuff",
    )
    
def unregister():
    from .texture_paint import ui as texture_paint_ui
    texture_paint_ui.unregister()
    current_preview.unregister()
    lightmap_charts.unregister()
    from . import tagtest_profiles
    tagtest_profiles.unregister()
    from . import game_view
    game_view.unregister()
    from .scenario import ai, objectives, scenario_save, trigger_volumes, devices
    devices.unregister()
    objectives.unregister()
    scenario_save.unregister()
    trigger_volumes.unregister()
    ai.unregister()
    from . import tag_farm
    tag_farm.shutdown()
    from . import haloscript
    haloscript.unregister()
    from .asset_wizard_ui import unregister as unregister_asset_wizard
    unregister_asset_wizard()
    restore_new_user_debug()
    del bpy.types.Scene.nwo_halo_launcher
    del bpy.types.Scene.nwo_shader_build
    for cls in classes:
        bpy.utils.unregister_class(cls)
