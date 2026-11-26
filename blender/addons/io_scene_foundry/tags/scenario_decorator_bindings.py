"""Reach's six persisted brush bindings and their verified native enum values."""
import struct

SLOTS=(('left','Left Mouse'),('right','Right Mouse'),('ctrl_left','Ctrl + Left'),
       ('ctrl_right','Ctrl + Right'),('alt_left','Alt + Left'),('alt_right','Alt + Right'))
COMMANDS=(
    ('PAINT','Airbrush Add','Scatter decorator placements'),
    ('TINT','Airbrush Color','Paint placement tint'),
    ('AIR_ERASE','Airbrush Erase','Remove individual placements at the paint rate'),
    ('DENSITY_SMOOTH','Density Smooth (Unavailable)','This command is inactive in the supported Reach Sapien build'),
    ('PRECISE_ADD','Precision Place','Place one decorator per click'),
    ('PRECISE_DELETE','Precision Delete','Remove the nearest decorator within Sapien’s 0.2 game-unit picking range'),
    ('SCALE','Scale','Multiply placement scale'),
    ('SCALE_ADD','Add Scale','Increase placement scale'),
    ('SCALE_SUBTRACT','Subtract Scale','Decrease placement scale'),
    ('RANDOM_ROTATION','Random Rotation','Randomize placement roll'),
    ('NORMAL','Rotate Around Normal','Rotate placements about the captured surface normal'),
    ('LOCAL_ROTATION','Rotate Local','Rotate around each placement’s up axis'),
    ('ERASE','Eraser','Remove all placements inside the brush'),
    ('REAPPLY','Reapply Type Settings','Reapply enabled decorator type properties'),
    ('RAISE','Raise to Floor','Cast upward from the offset ray start against Sapien editor collision'),
    ('DROP','Drop to Floor','Cast downward from the offset ray start against Sapien editor collision'),
    ('COMB','Comb','Turn placements along the stroke'),
    ('THIN','Thin','Space out crowded placements using each decorator type’s minimum distance'),
)
ITEMS=tuple((*row,i) for i,row in enumerate(COMMANDS))+(('UNSUPPORTED','Unsupported Saved Brush','Retain an unknown saved command without executing it',18),)
DEFAULTS=('PAINT','ERASE','SCALE_ADD','SCALE_SUBTRACT','DROP','RANDOM_ROTATION')


def read(raw):
    return tuple(COMMANDS[i][0] if 0<=i<len(COMMANDS) else 'UNSUPPORTED' for i in struct.unpack_from('<6i',raw))


def write(raw,values):
    if len(values)!=6:raise ValueError('A decorator brush has six mouse bindings.')
    result=bytearray(raw);indices={row[0]:i for i,row in enumerate(COMMANDS)}
    for i,value in enumerate(values):
        if value=='UNSUPPORTED':continue
        if value not in indices:raise ValueError('Unknown decorator brush command.')
        struct.pack_into('<i',result,i*4,indices[value])
    return bytes(result)


def slot(button,ctrl=False,alt=False):
    if button not in {'LEFTMOUSE','RIGHTMOUSE'} or ctrl and alt:
        raise ValueError('Use a left/right brush binding with Ctrl or Alt.')
    return ('ctrl_' if ctrl else 'alt_' if alt else '')+('left' if button=='LEFTMOUSE' else 'right')
