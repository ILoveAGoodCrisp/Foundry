"""Rendered object-ID silhouettes, with preview meshes for older captures."""
import gpu
import numpy as np
from mathutils import Matrix
from gpu_extras.batch import batch_for_shader


def preview_meshes(marker, depsgraph):
    """Yield evaluated preview meshes in marker-local coordinates, without edits."""
    def collection_meshes(collection, matrix, ancestors):
        if collection.as_pointer() in ancestors: return
        ancestors = ancestors | {collection.as_pointer()}
        matrix = matrix @ Matrix.Translation(-collection.instance_offset)
        for ob in collection.all_objects:
            if ob.hide_viewport: continue
            local = matrix @ ob.matrix_world
            if ob.type == 'MESH': yield ob.evaluated_get(depsgraph), local
            elif ob.instance_type == 'COLLECTION' and ob.instance_collection:
                yield from collection_meshes(ob.instance_collection, local, ancestors)
    if marker.instance_type == 'COLLECTION' and marker.instance_collection:
        yield from collection_meshes(marker.instance_collection, Matrix.Identity(4), set())
    inverse = marker.matrix_world.inverted_safe()
    for ob in marker.children_recursive:
        if ob.type == 'MESH' and ob.visible_get():
            yield ob.evaluated_get(depsgraph), inverse @ ob.matrix_world


class Highlights:
    def __init__(self, storage):
        self.storage = storage
        self.offscreen = None
        self.size = None
        self.cache = {}
        self.generation = None
        self.id_shader = self.id_pixels = self.id_selection = None
        self.id_serial = self.id_targets = None
        self.id_buffers = [None, None, None]
        self.id_index = 0
        self.id_size = None
        interface = gpu.types.GPUStageInterfaceInfo('foundry_highlight_position')
        interface.smooth('VEC4', 'gameClip')
        info = gpu.types.GPUShaderCreateInfo()
        info.vertex_in(0, 'VEC3', 'pos')
        info.vertex_out(interface)
        info.typedef_source('struct HighlightMatrices { mat4 viewModel; mat4 gameModel; };')
        info.uniform_buf(0, 'HighlightMatrices', 'matrices')
        info.push_constant('IVEC2', 'frameSize')
        info.push_constant('INT', 'kind')
        if storage:
            info.storage_buf(1, 'uint', 'depthPixels[]', qualifiers={'READ'})
            info.push_constant('INT', 'packedDepth')
            depth = '''uint bits=depthPixels[p.y*frameSize.x+p.x];
                float z=packedDepth!=0 ? float(bits&0xffffffu)/16777215.0 : uintBitsToFloat(bits);'''
        else:
            info.sampler(0, 'FLOAT_2D', 'engineDepth')
            depth = 'float z=texelFetch(engineDepth,p,0).r;'
        info.fragment_out(0, 'VEC4', 'mask')
        info.vertex_source('void main(){gl_Position=matrices.viewModel*vec4(pos,1);gameClip=matrices.gameModel*vec4(pos,1);}')
        info.fragment_source('''void main(){
            if(gameClip.w<=0.0) discard;
            vec3 clip=gameClip.xyz/gameClip.w;
            vec2 uv=vec2(clip.x*.5+.5,.5-clip.y*.5);
            if(any(lessThan(uv,vec2(0))) || any(greaterThanEqual(uv,vec2(1)))) discard;
            ivec2 p=ivec2(uv*vec2(frameSize));
            '''+depth+'''
            // Reversed engine depth. A small relative tolerance accommodates
            // preview tessellation and floating-point differences, not walls.
            if(z>0.0 && clip.z+max(0.0000001,abs(z)*.002)<z) discard;
            mask=kind==1 ? vec4(1,0,0,1) : vec4(0,1,0,1);
        }''')
        self.mask_shader = gpu.shader.create_from_info(info)
        self.matrices = gpu.types.GPUUniformBuf(gpu.types.Buffer('FLOAT', 32))
        info = gpu.types.GPUShaderCreateInfo()
        info.vertex_in(0, 'VEC2', 'pos')
        info.sampler(0, 'FLOAT_2D', 'maskImage')
        info.push_constant('VEC2', 'viewportOrigin')
        info.fragment_out(0, 'VEC4', 'colour')
        info.vertex_source('void main(){gl_Position=vec4(pos,0,1);}')
        info.fragment_source('''
            vec2 sampleMask(ivec2 p){
                if(any(lessThan(p,ivec2(0))) || any(greaterThanEqual(p,textureSize(maskImage,0)))) return vec2(0);
                return texelFetch(maskImage,p,0).rg;
            }
            void main(){
                ivec2 p=ivec2(gl_FragCoord.xy-viewportOrigin);
                vec2 center=sampleMask(p), high=center, low=center;
                for(int y=-2;y<=2;++y) for(int x=-2;x<=2;++x){
                    if(x*x+y*y>5) continue;
                    vec2 m=sampleMask(p+ivec2(x,y));high=max(high,m);low=min(low,m);
                }
                vec2 edge=high-low;
                if(edge.r>.5) colour=vec4(1.0,.22,.008,1.0);
                else if(edge.g>.5) colour=vec4(.015,.55,1.0,.95);
                else if(center.g>.5) colour=vec4(.015,.55,1.0,.10);
                else discard;
            }''')
        self.outline_shader = gpu.shader.create_from_info(info)
        self.quad = batch_for_shader(self.outline_shader, 'TRI_FAN',
            {'pos': ((-1,-1),(1,-1),(1,1),(-1,1))})

    def geometry(self, marker, depsgraph):
        key = marker.session_uid
        if key in self.cache: return self.cache[key]
        batches = []
        for ob, matrix in preview_meshes(marker, depsgraph):
            nwo = getattr(ob, 'nwo', None)
            mesh_type = getattr(nwo, 'mesh_type', '_connected_geometry_mesh_type_default')
            if mesh_type not in ('_connected_geometry_mesh_type_default', '_connected_geometry_mesh_type_poop'):
                continue
            mesh = ob.to_mesh()
            try:
                mesh.calc_loop_triangles()
                if not mesh.loop_triangles: continue
                vertices = np.empty((len(mesh.vertices),3),dtype=np.float32)
                indices = np.empty((len(mesh.loop_triangles),3),dtype=np.int32)
                mesh.vertices.foreach_get('co', vertices.ravel())
                mesh.loop_triangles.foreach_get('vertices', indices.ravel())
                transform = np.array(matrix,dtype=np.float32)
                vertices = vertices @ transform[:3,:3].T + transform[:3,3]
                batches.append(batch_for_shader(self.mask_shader, 'TRIS', {'pos':vertices}, indices=indices))
            finally:
                ob.to_mesh_clear()
        self.cache[key] = batches
        return batches

    def draw(self, engine, context, view, depsgraph):
        from . import camera_sync, game_view
        from .. import utils
        from ..game import game_view_geometry
        if getattr(view, 'undoing', False): return
        if len(view.frame) > 8:
            self.draw_ids(context, view)
            return
        generation = getattr(view, 'highlight_generation', 0)
        if generation != self.generation:
            self.cache.clear()
            self.generation = generation
        targets = []
        edits = getattr(view, 'edits', None)
        bindings = edits.bindings if edits is not None else {}
        for uid, binding in bindings.items():
            ob = context.view_layer.objects.get(binding.name)
            if ob is None: continue
            ob = ob.original
            if (ob.session_uid == uid and not binding.error and ob.select_get() and game_view.eligible(ob)
                    and game_view.object_tag(ob) == binding.definition):
                targets.append((ob, ob.evaluated_get(depsgraph).matrix_world, 1))
        hover = getattr(view, 'hover_result', None)
        if hover is not None:
            name, definition, handle, frame = hover
            ob = context.view_layer.objects.get(name)
            if ob is not None: ob = ob.original
            if ob is not None and game_view.eligible(ob) and game_view.object_tag(ob) == definition:
                if all(selected != ob for selected, _, _ in targets):
                    targets.append((ob, game_view.frame_matrix(frame), 2))
        # Retain the whole selection: evicting after eight markers rebuilt
        # every mesh on every frame when a larger group was selected.
        needed = {ob.session_uid for ob, _, _ in targets}
        for uid in self.cache.keys() - needed: del self.cache[uid]
        targets = [(self.geometry(ob, depsgraph), matrix, kind) for ob, matrix, kind in targets]
        targets = [target for target in targets if target[0]]
        if not targets: return
        size = context.region.width, context.region.height
        if self.size != size:
            if self.offscreen is not None: self.offscreen.free()
            self.offscreen = gpu.types.GPUOffScreen(*size)
            self.size = size
        projection, _, _ = game_view_geometry.matrices(view.frame[6])
        conversion = utils.halo_transform_matrix(Matrix.Identity(4))
        conversion = conversion @ camera_sync.remove_cinematic_anchor_offset(context, Matrix.Identity(4))
        game_projection = Matrix(projection) @ conversion
        shader = self.mask_shader
        viewport = gpu.state.viewport_get()
        depth, mask, blend = gpu.state.depth_test_get(), gpu.state.depth_mask_get(), gpu.state.blend_get()
        try:
            with self.offscreen.bind():
                gpu.state.viewport_set(0,0,*size)
                gpu.state.active_framebuffer_get().clear(color=(0,0,0,0), depth=1)
                gpu.state.depth_test_set('LESS_EQUAL')
                gpu.state.depth_mask_set(True)
                gpu.state.blend_set('NONE')
                shader.bind()
                shader.uniform_int('frameSize', view.frame[:2])
                if self.storage:
                    shader.storage_block('depthPixels', engine.depth_storage)
                    shader.uniform_int('packedDepth', int(view.frame[5] in (44,45)))
                else:
                    shader.uniform_sampler('engineDepth', engine.depth_texture)
                for batches, world, kind in targets:
                    matrices = np.concatenate((np.array(context.region_data.perspective_matrix @ world,dtype=np.float32).T.ravel(),
                                               np.array(game_projection @ world,dtype=np.float32).T.ravel()))
                    self.matrices.update(gpu.types.Buffer('FLOAT', 32, matrices))
                    shader.uniform_block('matrices', self.matrices)
                    shader.uniform_int('kind', kind)
                    for batch in batches: batch.draw(shader)
            gpu.state.viewport_set(*viewport)
            gpu.state.depth_test_set('NONE')
            gpu.state.depth_mask_set(False)
            gpu.state.blend_set('ALPHA')
            self.outline_shader.bind()
            self.outline_shader.uniform_sampler('maskImage', self.offscreen.texture_color)
            self.outline_shader.uniform_float('viewportOrigin', viewport[:2])
            self.quad.draw(self.outline_shader)
        finally:
            gpu.state.viewport_set(*viewport)
            gpu.state.depth_test_set(depth)
            gpu.state.depth_mask_set(mask)
            gpu.state.blend_set(blend)

    def draw_ids(self, context, view):
        from . import game_view
        from ..game import game_view_geometry
        # GPUOffScreen allocation changes the drawing target on some backends.
        # Keep the viewport's framebuffer explicitly for the final composite.
        viewport = gpu.state.viewport_get()
        framebuffer = gpu.state.active_framebuffer_get()
        selected = []
        for uid, binding in view.edits.bindings.items():
            ob = context.view_layer.objects.get(binding.name)
            if ob is not None: ob = ob.original
            if (ob is not None and ob.session_uid == uid and not binding.error and ob.select_get()
                    and game_view.eligible(ob) and game_view.object_tag(ob) == binding.definition):
                selected.append(binding.handle+1)
        selected = tuple(sorted(set(selected)))
        hover = 0
        if view.hover_result is not None:
            name, definition, handle, _ = view.hover_result
            ob = context.view_layer.objects.get(name)
            if ob is not None: ob = ob.original
            if ob is not None and game_view.eligible(ob) and game_view.object_tag(ob) == definition:
                hover = handle+1
        if not selected and not hover: return
        serial = id(view), view.serial
        targets = selected, hover
        width, height = view.frame[:2]
        if self.id_shader is None:
            info = gpu.types.GPUShaderCreateInfo()
            interface = gpu.types.GPUStageInterfaceInfo('foundry_object_mask_uv')
            interface.smooth('VEC2', 'screenUV')
            info.vertex_out(interface)
            info.vertex_in(0, 'VEC2', 'pos')
            info.push_constant('VEC4', 'crop')
            info.push_constant('IVEC2', 'frameSize')
            if self.storage:
                info.storage_buf(0, 'uint', 'objectIds[]', qualifiers={'READ'})
                info.storage_buf(1, 'uint', 'selectedIds[]', qualifiers={'READ'})
                info.push_constant('INT', 'selectedCount')
                info.push_constant('INT', 'hoverID')
                read = '''uint id=objectIds[p.y*frameSize.x+p.x];
                    if(id==0u) discard;
                    int low=0, high=selectedCount;
                    while(low<high){int mid=(low+high)/2;if(selectedIds[mid]<id)low=mid+1;else high=mid;}
                    int kind=(low<selectedCount && selectedIds[low]==id) ? 1 : (id==uint(hoverID) ? 2 : 0);'''
            else:
                info.sampler(0, 'FLOAT_2D', 'classifiedIds')
                read = 'int kind=int(texelFetch(classifiedIds,p,0).r);'
            info.fragment_out(0, 'VEC4', 'mask')
            info.vertex_source('void main(){gl_Position=vec4(pos,0,1);screenUV=pos*.5+.5;}')
            info.fragment_source('''void main(){
                vec2 uv=vec2(mix(crop.x,crop.z,screenUV.x),mix(crop.w,crop.y,screenUV.y));
                if(any(lessThan(uv,vec2(0))) || any(greaterThanEqual(uv,vec2(1)))) discard;
                ivec2 p=ivec2(uv*vec2(frameSize));
                '''+read+'''
                if(kind==0) discard;
                mask=kind==1 ? vec4(1,0,0,1) : vec4(0,1,0,1);
            }''')
            self.id_shader = gpu.shader.create_from_info(info)
            self.id_quad = batch_for_shader(self.id_shader, 'TRI_FAN', {'pos':((-1,-1),(1,-1),(1,1),(-1,1))})
        if self.storage:
            if serial != self.id_serial:
                raw = view.frame[8]
                if self.id_size != len(raw):
                    self.id_buffers = [None, None, None]
                    self.id_size = len(raw)
                buffer = gpu.types.Buffer('UBYTE', len(raw), raw)
                if self.id_buffers[self.id_index] is None:
                    self.id_buffers[self.id_index] = gpu.types.GPUStorageBuf(buffer)
                else: self.id_buffers[self.id_index].update(buffer)
                self.id_pixels = self.id_buffers[self.id_index]
                self.id_index = (self.id_index+1) % 3
            if self.id_targets is None or self.id_targets[0] != selected:
                raw = np.array(selected or (0,), dtype=np.uint32).tobytes()
                self.id_selection = gpu.types.GPUStorageBuf(gpu.types.Buffer('UBYTE', len(raw), raw))
        elif serial != self.id_serial or targets != self.id_targets:
            ids = np.frombuffer(view.frame[8], dtype='<u4')
            values = np.zeros(len(ids), dtype=np.float32)
            if hover: values[ids == hover] = 2
            if selected: values[np.isin(ids, selected)] = 1
            self.id_pixels = gpu.types.GPUTexture((width,height), format='R32F',
                data=gpu.types.Buffer('FLOAT', len(values), values))
        self.id_serial, self.id_targets = serial, targets
        size = context.region.width, context.region.height
        if self.size != size:
            if self.offscreen is not None: self.offscreen.free()
            self.offscreen = gpu.types.GPUOffScreen(*size)
            self.size = size
        projection, _, _ = game_view_geometry.matrices(view.frame[6])
        crop = game_view_geometry.crop(projection, context.region_data.window_matrix)
        depth, mask, blend = gpu.state.depth_test_get(), gpu.state.depth_mask_get(), gpu.state.blend_get()
        try:
            with self.offscreen.bind():
                gpu.state.viewport_set(0,0,*size)
                gpu.state.active_framebuffer_get().clear(color=(0,0,0,0))
                gpu.state.depth_test_set('NONE');gpu.state.depth_mask_set(False);gpu.state.blend_set('NONE')
                shader = self.id_shader;shader.bind()
                shader.uniform_float('crop', crop);shader.uniform_int('frameSize', (width,height))
                if self.storage:
                    shader.storage_block('objectIds', self.id_pixels)
                    shader.storage_block('selectedIds', self.id_selection)
                    shader.uniform_int('selectedCount', len(selected))
                    shader.uniform_int('hoverID', hover if hover < 0x80000000 else hover-0x100000000)
                else: shader.uniform_sampler('classifiedIds', self.id_pixels)
                self.id_quad.draw(shader)
            with framebuffer.bind():
                gpu.state.viewport_set(*viewport)
                gpu.state.depth_test_set('NONE');gpu.state.depth_mask_set(False);gpu.state.blend_set('ALPHA')
                self.outline_shader.bind()
                self.outline_shader.uniform_sampler('maskImage', self.offscreen.texture_color)
                self.outline_shader.uniform_float('viewportOrigin', viewport[:2])
                self.quad.draw(self.outline_shader)
        finally:
            gpu.state.viewport_set(*viewport)
            gpu.state.depth_test_set(depth);gpu.state.depth_mask_set(mask);gpu.state.blend_set(blend)
