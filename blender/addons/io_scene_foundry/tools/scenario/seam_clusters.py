"""Navigate to compiled seam clusters and copy their authored assignments."""
from pathlib import Path
from textwrap import wrap

import bpy

from ...tags import scenario_clusters as tags
from ...tags.scenario_structure_inspection import dependency_path, file_signature
from . import environment, environment_assignments, structure_inspection, workspaces


def selection(context):
    from . import clusters
    state = clusters.browser(context)
    if (state is None or state.view != 'SEAMS' or state.seam_preview or workspaces.mode(context.workspace) != 'BSP'
            or not workspaces.editing_source(context.workspace, state.source)):
        return None
    seam = structure_inspection.selected_seam(state)
    topology = structure_inspection.seam_catalog(state)
    return (state, topology, seam) if seam and topology else None


def token(state, topology, seam):
    return repr((state.scene.session_uid, state.root, state.source, id(topology), seam.path, seam.geometry.index))


def endpoints(seam):
    return {f'{link.index} · {Path(link.path).stem} · Cluster {i}': (link, i)
            for link in seam.links if link.stamp for i in link.clusters}


def check_files(state, topology, *links):
    inputs = dict(topology.inputs)
    inputs.update((link.path, link.signature) for link in links)
    for path, expected in inputs.items():
        try:
            current = file_signature(dependency_path(state.root, path))
        except OSError as exc:
            raise ValueError(f'{Path(path).name} is unavailable. Reload Cluster Data.') from exc
        if current != expected:
            raise ValueError(f'{Path(path).name} changed. Reload Cluster Data.')


def resolve_bsp(link):
    from . import clusters
    bsp = next((bsp for bsp in clusters._catalog.bsps if bsp.index == link.index and
                tags.key(bsp.path) == tags.key(link.path)), None)
    if bsp is None:
        raise ValueError('The seam’s BSP binding changed. Reload Cluster Data.')
    return bsp


class NWO_OT_OpenSeamCluster(bpy.types.Operator):
    bl_idname = 'nwo.open_seam_cluster'
    bl_label = 'Open Seam Cluster'
    bl_description = 'Open the compiled cluster’s properties at the current camera position'
    bl_options = {'INTERNAL'}

    bsp: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})
    cluster: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'})
    seam: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return selection(context) is not None

    def execute(self, context):
        current = selection(context)
        if current is None:
            return {'CANCELLED'}
        state, topology, seam = current
        try:
            if self.seam and self.seam != token(state, topology, seam):
                raise ValueError('The selected seam changed. Choose its cluster again.')
            link = next((link for link in seam.links if link.index == self.bsp and link.stamp
                         and self.cluster in link.clusters), None)
            if link is None:
                raise ValueError('Choose a cluster linked to the selected seam.')
            check_files(state, topology, link)
            bsp = resolve_bsp(link)
            environment_assignments.show_cluster(context, state, bsp.path, self.cluster, compiled_stamp=link.stamp)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class NWO_SeamClusterChoice(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()


class NWO_OT_CopySeamPreset(bpy.types.Operator):
    bl_idname = 'nwo.copy_seam_preset'
    bl_label = 'Copy Preset Between Seam Clusters'
    bl_description = 'Copy a cluster assignment to a chosen BSP on the same seam. Save with Save Scenario Tag'
    bl_options = {'UNDO', 'INTERNAL'}

    choices: bpy.props.CollectionProperty(type=NWO_SeamClusterChoice, options={'SKIP_SAVE'})
    source: bpy.props.StringProperty(name='Source', options={'SKIP_SAVE'})
    target: bpy.props.StringProperty(name='Destination', options={'SKIP_SAVE'})
    field: bpy.props.EnumProperty(name='Preset', items=tuple(
        (key, label, '') for key, (label, _) in tags.ASSIGNMENTS.items()), options={'SKIP_SAVE'})
    match_acoustics: bpy.props.BoolProperty(name='Match Source BSP Default', options={'SKIP_SAVE'},
        description='If the source inherits acoustics, assign its BSP default explicitly to the destination')

    @classmethod
    def poll(cls, context):
        current = selection(context)
        return bool(current and environment.editable(context) and
                    len({link.index for link in current[2].links if link.stamp and link.clusters}) >= 2)

    def invoke(self, context, _event):
        state, topology, seam = selection(context)
        draft = context.scene.nwo_cluster_draft
        self.baseline = token(state, topology, seam), draft.revision, draft.token
        items = endpoints(seam)
        self.choices.clear()
        for label in items:
            self.choices.add().name = label
        self.source = next(iter(items))
        source_link, _ = items[self.source]
        self.target = next(label for label, (link, _) in items.items() if link.index != source_link.index)
        self.field = state.portal_field
        return context.window_manager.invoke_props_dialog(self, width=510, confirm_text='Copy Preset')

    def pair(self, context):
        from . import clusters
        current = selection(context)
        if current is None:
            raise ValueError('Choose a compiled seam.')
        state, topology, seam = current
        draft = context.scene.nwo_cluster_draft
        baseline = getattr(self, 'baseline', None)
        if baseline is not None and baseline != (token(state, topology, seam), draft.revision, draft.token):
            raise ValueError('The seam or cluster draft changed. Open Copy Preset again.')
        items = endpoints(seam)
        if self.source not in items or self.target not in items:
            raise ValueError('Choose a source and destination from the seam’s cluster list.')
        left, right = items[self.source], items[self.target]
        if left[0].index == right[0].index:
            raise ValueError('Choose clusters in different BSPs.')
        sides = []
        for link, index in (left, right):
            bsp = resolve_bsp(link)
            preset = clusters.cluster_preset(draft, bsp, index, self.field, stamp=link.stamp,
                                             checksum=link.checksum, count=link.cluster_count)
            sides.append((bsp, link, preset))
        return state, topology, draft, sides

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop_search(self, 'source', self, 'choices')
        layout.prop_search(self, 'target', self, 'choices')
        layout.prop(self, 'field')
        try:
            _, _, draft, (source, target) = self.pair(context)
            layout.label(text=f'Source · {source[2].label}')
            layout.label(text=f'Destination · {target[2].label}')
            if self.field == 'acoustics' and source[2].value == -1:
                layout.prop(self, 'match_acoustics')
                if self.match_acoustics:
                    layout.label(text=f'Copy · {self.assignment(draft, source, target).label}')
        except ValueError as exc:
            for line in wrap(str(exc), width=64):
                layout.label(text=line, icon='INFO')

    def assignment(self, draft, source, target):
        from . import clusters
        bsp, link, preset = source
        if self.field != 'acoustics' or preset.value != -1 or not self.match_acoustics:
            return preset
        preset = clusters.cluster_preset(draft, bsp, -1, tags.DEFAULT_ACOUSTICS, stamp=link.stamp,
                                         checksum=link.checksum, count=link.cluster_count)
        if preset.value == -1:
            bsp, link, _ = target
            destination = clusters.cluster_preset(draft, bsp, -1, tags.DEFAULT_ACOUSTICS, stamp=link.stamp,
                                                  checksum=link.checksum, count=link.cluster_count)
            if destination.value != -1:
                raise ValueError('The source BSP has no acoustic default. Clear Match Source BSP Default to copy inheritance.')
        return preset

    def execute(self, context):
        from . import clusters
        try:
            if not environment.editable(context):
                raise ValueError('Load editable scenario cluster data first.')
            state, topology, draft, (source, target) = self.pair(context)
            _, source_link, _ = source
            bsp, target_link, after = target
            check_files(state, topology, source_link, target_link)
            before = self.assignment(draft, source, target)
            if before.value == after.value:
                self.report({'INFO'}, 'The destination already uses this assignment.')
                return {'CANCELLED'}
            clusters.stage_row(draft, bsp, target_link.stamp, after.cluster, self.field, before.value, after.baseline)
        except ValueError as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        clusters.redraw()
        return {'FINISHED'}


classes = (NWO_SeamClusterChoice, NWO_OT_OpenSeamCluster, NWO_OT_CopySeamPreset)
