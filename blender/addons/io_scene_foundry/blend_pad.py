"""Shared Mantini/HaloScript blend graph geometry and drawing."""


def point(rect, x, y):
    """Continuous Bonobo axes: top=-1, bottom=+1, clamped to the graph."""
    left, bottom, size = rect
    return (max(-1.0, min(1.0, (x-left)/size*2-1)),
            max(-1.0, min(1.0, 1-(y-bottom)/size*2)))


def drag_point(rect, current, dx, dy, *, fine=False):
    """Move from the current value; Shift reduces sensitivity to one tenth."""
    scale = (0.2 if fine else 2.0) / rect[2]
    return (max(-1.0, min(1.0, current[0] + dx*scale)),
            max(-1.0, min(1.0, current[1] - dy*scale)))


def visible_bounds(area, region):
    """Window-local bounds excluding overlapping Blender toolbars/sidebars."""
    left, bottom, right, top = 0, 0, region.width, region.height
    for other in area.regions:
        if other.type not in {'TOOLS', 'UI', 'HEADER', 'TOOL_HEADER', 'ASSET_SHELF', 'ASSET_SHELF_HEADER'}:
            continue
        x, y = other.x-region.x, other.y-region.y
        end_x, end_y = x+other.width, y+other.height
        if other.width <= 1 or other.height <= 1 or end_x <= 0 or x >= region.width or end_y <= 0 or y >= region.height:
            continue
        if other.type in {'TOOLS', 'UI'}:
            if x <= 0:
                left = max(left, end_x)
            elif end_x >= region.width:
                right = min(right, x)
        elif y <= 0:
            bottom = max(bottom, end_y)
        elif end_y >= region.height:
            top = min(top, y)
    return left, bottom, right, top


def rectangle(width, height, *, bounds=None, position=None):
    left, bottom, right, top = bounds or (0, 0, width, height)
    size = max(40, min(320, right-left-74, top-bottom-164))
    # Center the complete panel, including its 80px header and 60px footer.
    x, y = position if position is not None else ((left+right-size)/2, (bottom+top-size)/2-10)
    x = max(left+37, min(x, right-size-37))
    y = max(bottom+72, min(y, top-size-92))
    return x, y, size


def header_rectangle(rect):
    x, y, size = rect
    return x-25, y+size+25, size+50, 55


def in_header(rect, x, y):
    left, bottom, width, height = header_rectangle(rect)
    return left <= x <= left+width and bottom <= y <= bottom+height


def draw(shader, rect, point, channel, *, title='Blend Screen Graph', closing=False, movable=False, fine_drag=False):
    import blf
    import gpu
    from gpu_extras.batch import batch_for_shader
    x, y, size = rect
    def batch(kind, points, color):
        shader.bind()
        shader.uniform_float('color', color)
        batch_for_shader(shader, kind, {'pos': [(a,b,0) for a,b in points]}).draw(shader)
    def label(px, py, text, color=(.9,.9,.9,1)):
        blf.position(0, px, py, 0)
        blf.size(0, 14)
        blf.color(0, *color)
        blf.draw(0, text)
    gpu.state.blend_set('ALPHA')
    try:
        batch('TRI_FAN', [(x-25,y-60),(x+size+25,y-60),(x+size+25,y+size+80),(x-25,y+size+80)], (.035,.035,.035,.97))
        if movable:
            hx, hy, hw, hh = header_rectangle(rect)
            batch('TRI_FAN', [(hx,hy),(hx+hw,hy),(hx+hw,hy+hh),(hx,hy+hh)], (.08,.08,.08,1))
            for offset in (0, 4, 8):
                batch('LINES', [(x+size+4,y+size+58+offset),(x+size+16,y+size+58+offset)], (.55,.55,.55,1))
        for i in range(11):
            v = i*size/10
            batch('LINES', [(x+v,y),(x+v,y+size),(x,y+v),(x+size,y+v)], (.17,.17,.17,1))
        batch('LINES', [(x+size/2,y),(x+size/2,y+size),(x,y+size/2),(x+size,y+size/2)], (.45,.45,.45,1))
        px, py = x+(point[0]+1)*size/2, y+(1-point[1])*size/2
        batch('LINES', [(px,y),(px,y+size),(x,py),(x+size,py)], (.3,.65,1,1))
        batch('TRI_FAN', [(px-5,py-5),(px+5,py-5),(px+5,py+5),(px-5,py+5)], (.4,.8,1,1))
        label(x,y+size+57,title)
        label(x,y+size+34,channel[:42])
        label(x,y+size+9,'Top: -1')
        label(x,y-20,f'X {point[0]:+.4f}   Y {point[1]:+.4f}   Bottom: +1')
        hint = ('Shift: fine • Enter / Esc closes' if fine_drag else
                'Drag title to move • Enter / Esc closes' if movable else 'Drag • Enter / Esc closes')
        label(x,y-43,'Finishing…' if closing else hint)
    finally:
        gpu.state.blend_set('NONE')
