"""Perspective/orthographic texel footprint for authored detail mips.

Mapped UV gradients are evaluated on the shaded surface, so shared materials,
instances and geometry/UV edits need no mesh attributes or density cache. A
scene uniform supplies projection scale and output dimensions. For multiple
shaded viewports on one scene, the largest region supplies these two values.
"""
import bpy
from bpy.app.handlers import persistent

VIEW_WIDTH = '_foundry_mip_view_width'
VIEW_HEIGHT = '_foundry_mip_view_height'
PROJECTION = '_foundry_mip_projection'
_rendering = False


def pixel_dimensions(tree):
    """Scene-aware render dimensions; viewport overrides are preview-only."""
    def value(path):
        node = tree.nodes.new('ShaderNodeAttribute')
        node.attribute_type = 'VIEW_LAYER'
        node.attribute_name = path
        return node.outputs['Fac']
    percentage = _node(tree, 'ShaderNodeMath', value('render.resolution_percentage'), .01,
                       operation='MULTIPLY').outputs[0]
    dimensions = []
    for axis, override in zip(('x','y'), (VIEW_WIDTH, VIEW_HEIGHT)):
        render = _node(tree, 'ShaderNodeMath', value('render.resolution_'+axis), percentage,
                       operation='MULTIPLY').outputs[0]
        viewport = value(override)
        use = _node(tree, 'ShaderNodeMath', viewport, 0, operation='GREATER_THAN').outputs[0]
        mix = tree.nodes.new('ShaderNodeMix'); mix.data_type = 'FLOAT'
        for source, port in ((use, mix.inputs[0]), (render, mix.inputs[2]), (viewport, mix.inputs[3])):
            tree.links.new(source, port)
        dimensions.append(_node(tree, 'ShaderNodeMath', mix.outputs[0], 1, operation='MAXIMUM').outputs[0])
    return dimensions


def _set_view_size(scene, size):
    changed = False
    for key, value in zip((VIEW_WIDTH, VIEW_HEIGHT), size):
        if scene.get(key, 0) != value:
            scene[key] = value
            changed = True
    if changed:
        scene.update_tag()
    return changed


def _set_projection(scene, matrix):
    # Only the diagonal and perspective divide affect local derivatives.
    # Camera pose comes from shader coordinates; lens shift is a constant.
    value = (abs(matrix[0][0])*.5, abs(matrix[1][1])*.5, float(abs(matrix[3][3]) < .5))
    if tuple(scene.get(PROJECTION, ())) != value:
        scene[PROJECTION] = value
        # ID properties do not invalidate the evaluated scene automatically.
        # Material preview reads these uniforms from that evaluated copy.
        scene.update_tag()
        return True
    return False


def _render_projection(scene):
    if scene.camera:
        depsgraph = bpy.context.evaluated_depsgraph_get()
        camera = scene.camera.evaluated_get(depsgraph)
        return _set_projection(scene, camera.calc_matrix_camera(depsgraph,
            x=scene.render.resolution_x, y=scene.render.resolution_y,
            scale_x=scene.render.pixel_aspect_x, scale_y=scene.render.pixel_aspect_y))


def update_viewports():
    # A scene has one attribute value, so multiple shaded views use the largest
    # region's resolution/FOV. UV density and view orientation evaluate per view.
    if _rendering or bpy.app.is_job_running('RENDER'):
        return .5
    sizes = {}
    views = []
    if not bpy.app.background:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                space = area.spaces.active
                if area.type != 'VIEW_3D' or space.shading.type not in {'MATERIAL','RENDERED'}:
                    continue
                region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                if region is None or space.region_3d is None:
                    continue
                views.append((window.scene, area))
                size = max(1, region.width), max(1, region.height)
                previous = sizes.get(window.scene, ((0,0), None))[0]
                if size[0]*size[1] > previous[0]*previous[1]:
                    # Window matrix already includes viewport camera zoom;
                    # its coordinate domain is the entire region, not the frame.
                    sizes[window.scene] = (size, space.region_3d.window_matrix.copy())
    changed_scenes = set()
    for scene in bpy.data.scenes:
        if scene in sizes:
            size, matrix = sizes[scene]
            changed = _set_view_size(scene, size)
            changed = _set_projection(scene, matrix) or changed
        else:
            changed = _set_view_size(scene, (0,0))
            changed = _render_projection(scene) or changed
        if changed:
            changed_scenes.add(scene)
    for scene, area in views:
        if scene in changed_scenes:
            area.tag_redraw()
    return .5


@persistent
def render_begin(scene, *args):
    global _rendering
    _rendering = True
    for scene in bpy.data.scenes:
        _set_view_size(scene, (0,0))
        _render_projection(scene)


@persistent
def render_end(scene, *args):
    global _rendering
    _rendering = False


@persistent
def reset_viewports(*args):
    global _rendering
    _rendering = False
    # The persistent timer reads the new viewport after Blender has laid it out.


def register():
    if not bpy.app.background and not bpy.app.timers.is_registered(update_viewports):
        bpy.app.timers.register(update_viewports, first_interval=.1, persistent=True)
    for handlers, fn in ((bpy.app.handlers.load_post, reset_viewports),
                         (bpy.app.handlers.render_init, render_begin),
                         (bpy.app.handlers.render_pre, render_begin),
                         (bpy.app.handlers.render_complete, render_end),
                         (bpy.app.handlers.render_cancel, render_end)):
        if fn not in handlers:
            handlers.append(fn)


def unregister():
    if bpy.app.timers.is_registered(update_viewports):
        bpy.app.timers.unregister(update_viewports)
    for handlers, fn in ((bpy.app.handlers.load_post, reset_viewports),
                         (bpy.app.handlers.render_init, render_begin),
                         (bpy.app.handlers.render_pre, render_begin),
                         (bpy.app.handlers.render_complete, render_end),
                         (bpy.app.handlers.render_cancel, render_end)):
        if fn in handlers:
            handlers.remove(fn)


def _node(tree, kind, *values, operation=None):
    node = tree.nodes.new(kind)
    if operation:
        node.operation = operation
    for port, value in zip(node.inputs, values):
        if isinstance(value, bpy.types.NodeSocket):
            tree.links.new(value, port)
        else:
            port.default_value = value
    return node


def footprint(tree, uv, resolution, width, height):
    """Largest singular value of the mapped texel/screen-pixel Jacobian.

    Bump's unnormalized result is N - surface_gradient(height). Recovering
    that gradient from its normal output lets the shader measure UV density
    on the evaluated world-space surface, including instances and modifiers.
    Camera-space gradients and the current projection supply screen density.
    Avoid Window-coordinate derivatives: Cycles supplies a synthetic screen
    derivative unrelated to its compact surface-differential basis on slopes.
    """
    def math(op, a, b=0):
        return _node(tree, 'ShaderNodeMath', a, b, operation=op).outputs[0]
    def vec(op, a, b=(0,0,0)):
        return _node(tree, 'ShaderNodeVectorMath', a, b, operation=op).outputs[0 if op != 'DOT_PRODUCT' else 1]
    def scale(a, factor):
        node = _node(tree, 'ShaderNodeVectorMath', a, operation='SCALE')
        tree.links.new(factor, node.inputs['Scale'])
        return node.outputs[0]
    normal = tree.nodes.new('ShaderNodeNewGeometry').outputs['True Normal']
    def gradient(value):
        bump = tree.nodes.new('ShaderNodeBump')
        bump.inputs['Strength'].default_value = 1
        bump.inputs['Distance'].default_value = 1
        bump.inputs['Filter Width'].default_value = 1
        tree.links.new(value, bump.inputs['Height'])
        tree.links.new(normal, bump.inputs['Normal'])
        perturbed = bump.outputs['Normal']
        divisor = math('MAXIMUM', vec('DOT_PRODUCT', perturbed, normal), 1e-12)
        return vec('SUBTRACT', normal, scale(perturbed, math('DIVIDE', 1, divisor)))
    uv = _node(tree, 'ShaderNodeSeparateXYZ', uv)
    camera = _node(tree, 'ShaderNodeSeparateXYZ', tree.nodes.new('ShaderNodeTexCoord').outputs['Camera'])
    projection = tree.nodes.new('ShaderNodeAttribute')
    projection.attribute_type = 'VIEW_LAYER'
    projection.attribute_name = PROJECTION
    projection = _node(tree, 'ShaderNodeSeparateXYZ', projection.outputs['Vector'])
    # Camera Z has opposite signs in Eevee and Cycles. Distance is positive
    # in both; reflection of the camera axes does not change singular values.
    depth = math('MAXIMUM', math('ABSOLUTE', camera.outputs[2]), 1e-12)
    divisor = math('ADD', math('MULTIPLY', depth, projection.outputs[2]),
                   math('SUBTRACT', 1, projection.outputs[2]))
    x = math('MULTIPLY', math('DIVIDE', camera.outputs[0], divisor), projection.outputs[0])
    y = math('MULTIPLY', math('DIVIDE', camera.outputs[1], divisor), projection.outputs[1])
    gu, gv = gradient(uv.outputs[0]), gradient(uv.outputs[1])
    gx, gy = gradient(x), gradient(y)
    # Normalize before inversion to keep the determinant stable at large
    # scene scales. Invalid/degenerate projections safely keep the top mip.
    lx = math('SQRT', vec('DOT_PRODUCT', gx, gx))
    ly = math('SQRT', vec('DOT_PRODUCT', gy, gy))
    nx = scale(gx, math('DIVIDE', 1, math('MAXIMUM', lx, 1e-20)))
    ny = scale(gy, math('DIVIDE', 1, math('MAXIMUM', ly, 1e-20)))
    cosine = vec('DOT_PRODUCT', nx, ny)
    det = math('MAXIMUM', math('SUBTRACT', 1, math('MULTIPLY', cosine, cosine)), 1e-12)
    px = scale(vec('SUBTRACT', nx, scale(ny, cosine)), math('DIVIDE', 1, math('MULTIPLY', det, lx)))
    py = scale(vec('SUBTRACT', ny, scale(nx, cosine)), math('DIVIDE', 1, math('MULTIPLY', det, ly)))
    a = math('DIVIDE', math('MULTIPLY', vec('DOT_PRODUCT', gu, px), width), resolution[0])
    b = math('DIVIDE', math('MULTIPLY', vec('DOT_PRODUCT', gu, py), width), resolution[1])
    c = math('DIVIDE', math('MULTIPLY', vec('DOT_PRODUCT', gv, px), height), resolution[0])
    d = math('DIVIDE', math('MULTIPLY', vec('DOT_PRODUCT', gv, py), height), resolution[1])
    xx = math('ADD', math('MULTIPLY', a,a), math('MULTIPLY', c,c))
    yy = math('ADD', math('MULTIPLY', b,b), math('MULTIPLY', d,d))
    xy = math('ADD', math('MULTIPLY', a,b), math('MULTIPLY', c,d))
    delta = math('SUBTRACT', xx, yy)
    discriminant = math('SQRT', math('ADD', math('MULTIPLY', delta,delta),
                                   math('MULTIPLY', 4, math('MULTIPLY', xy,xy))))
    return math('SQRT', math('MULTIPLY', .5, math('ADD', math('ADD', xx,yy), discriminant)))
