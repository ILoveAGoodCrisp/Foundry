"""Saved configuration and reversible visibility records for render culling."""
import bpy


class NWO_RenderCullingCollection(bpy.types.PropertyGroup):
    collection: bpy.props.PointerProperty(type=bpy.types.Collection)


class NWO_RenderCullingVisibility(bpy.types.PropertyGroup):
    object: bpy.props.PointerProperty(type=bpy.types.Object)
    hide_render: bpy.props.BoolProperty()


class NWO_RenderCullingSettings(bpy.types.PropertyGroup):
    frustum: bpy.props.BoolProperty(name='Camera Frustum', default=True,
        description='Hide mesh bounds entirely outside the active camera view and clipping range')
    distance: bpy.props.BoolProperty(name='Distance', default=False,
        description='Hide mesh bounds whose nearest point is beyond the maximum camera distance')
    occlusion: bpy.props.BoolProperty(name='Occlusion (Conservative)', default=False,
        description='Hide objects only when retained opaque geometry covers their entire projected bound; '
                    'recognises Halo shader options and Foundry face visibility. '
                    'Partially covered or uncertain bounds remain visible. Adds analysis time')
    occluders: bpy.props.CollectionProperty(type=NWO_RenderCullingCollection)
    occlusion_budget: bpy.props.IntProperty(name='Occluder Triangle Budget', default=200000, min=100, max=2000000,
        description='Maximum blocker triangles inspected per frame. A limit keeps uncertain objects visible; '
                    'use occluder collections to focus this budget on large opaque walls')
    margin: bpy.props.FloatProperty(name='Camera Margin (%)', default=5, min=0, max=100,
        description='Extra percentage of the full frame width and height retained on each edge')
    max_distance: bpy.props.FloatProperty(name='Maximum Distance', default=100, min=.001,
        subtype='DISTANCE', description='Distance to the nearest point of the world-space bounding box')
    scope: bpy.props.EnumProperty(name='Scope', default='SCENE', items=(
        ('SCENE', 'Entire Scene', 'All mesh objects in this scene'),
        ('SELECTED', 'Selected Objects', 'Only selected mesh objects'),
        ('COLLECTIONS', 'Selected Collections', 'Collections chosen below, including child collections')))
    collections: bpy.props.CollectionProperty(type=NWO_RenderCullingCollection)
    exclusions: bpy.props.CollectionProperty(type=NWO_RenderCullingCollection)
    preserve_lighting: bpy.props.BoolProperty(name='Preserve Shadows and Indirect Lighting', default=True,
        description='Conservatively retain any object visible to shadow, diffuse, glossy, transmission or volume rays; '
                    'most normal Cycles meshes will be retained. Other render engines retain all meshes')
    animation: bpy.props.EnumProperty(name='Evaluate', default='CURRENT', items=(
        ('CURRENT', 'Current Frame', 'Snapshot at the current frame and subframe'),
        ('RANGE', 'Entire Frame Range', 'Check every integer frame from scene start to end; retain objects visible in any frame')))
    records: bpy.props.CollectionProperty(type=NWO_RenderCullingVisibility)
    report: bpy.props.StringProperty(options={'HIDDEN'})
