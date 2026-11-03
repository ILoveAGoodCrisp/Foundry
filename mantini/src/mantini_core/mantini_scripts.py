"""Mantini script syntax, legacy substitutions and owned-preview bindings.

Parsing is data-only. Expressions execute only through an explicitly started
Mantini job, in its cancellable native thread. No Python or shell evaluation.
"""
import re

from foundry_runtime.reach_model import quote

MAX_SCRIPT = 8192
_TOKEN = re.compile(r'\s+|;[^\n]*|"(?:\\.|[^"\\])*"|[()]|%[^%\r\n]+%|[^\s();"]+')
_REFERENCE = re.compile(r'%([^%]+)%\Z')
_VS = frozenset('go_to go_by go_to_vehicle go_to_and_face go_to_and_posture fly_to fly_by fly_to_and_face move_in_direction '
                'aim aim_player face face_player look look_player shoot shoot_point crouch walk lower_weapon '
                'vehicle_boost vehicle_speed vehicle_speed_instantaneous force_combat_status posture_set posture_exit '
                'grenade action action_at_object action_at_player melee_direction player_melee smash_direction pause '
                'use_equipment jump jump_to_point enable_targeting enable_looking enable_moving enable_dialogue '
                'enable_pathfinding_failsafe stop_custom_animation teleport'.split())


def parse(source):
    if not isinstance(source, str) or len(source) > MAX_SCRIPT:
        raise ValueError('Custom scripts must be at most 8192 characters')
    if any(ord(c) < 32 and c not in '\t\r\n' for c in source): raise ValueError('Invalid script control character')
    roots, stack, end = [], [], 0
    count = 0
    for match in _TOKEN.finditer(source):
        if match.start() != end: raise ValueError('Unclosed string in custom script')
        end = match.end()
        token = match.group()
        if token.isspace() or token.startswith(';'): continue
        count += 1
        if count > 2048: raise ValueError('Custom script contains too many tokens')
        if token == '(':
            if len(stack) >= 32: raise ValueError('Custom script is nested too deeply')
            row = []
            (stack[-1] if stack else roots).append(row)
            stack.append(row)
        elif token == ')':
            if not stack or not stack[-1]: raise ValueError('Unmatched or empty script parentheses')
            stack.pop()
        elif not stack:
            raise ValueError('Wrap each custom command in parentheses')
        else: stack[-1].append(token)
    if end != len(source) or stack: raise ValueError('Unclosed custom script expression')
    return roots


def serialize(node):
    return '(' + ' '.join(serialize(n) for n in node) + ')' if isinstance(node, list) else node


def statements(source):
    def flatten(node):
        if node and node[0] == 'begin' and all(isinstance(n, list) for n in node[1:]):
            for child in node[1:]: yield from flatten(child)
        else: yield node
    return tuple(row for node in parse(source) for row in flatten(node))


def _walk(nodes):
    for node in nodes:
        if isinstance(node, list): yield from _walk(node)
        else: yield node


def references(source):
    result = {'points': set(), 'squads': set(), 'vehicles': set()}
    # Host-managed deployments must be individual steps; putting one inside a
    # native conditional would otherwise send an invented HS function to Reach.
    def check(node, root=False):
        if not isinstance(node, list): return
        if node[0] == 'foundry_deploy_equipment' and not root:
            raise ValueError('Targeted equipment must be a separate script statement, outside conditionals and loops')
        for child in node: check(child)
    for node in statements(source): check(node, True)
    for token in _walk(parse(source)):
        if token.startswith('"'): continue
        match = _REFERENCE.fullmatch(token)
        if not match: continue
        ref = match[1]
        if ref in {'ai', 'ai_object'}: continue
        kind, sep, name = ref.partition(':')
        category = {'point': 'points', 'custom_squad': 'squads', 'custom_vehicle_squad': 'squads',
                    'get_vehicle_variable': 'vehicles'}.get(kind)
        if not sep or not name or category is None: raise ValueError(f'Unknown script binding: {token}')
        quote(name)
        result[category].add(name)
    return result


def per_actor(source):
    return any(token in {'%ai%', '%ai_object%'} for token in _walk(parse(source)))


def render(source, actor, obj, point, squads, vehicle):
    references(source)
    def emit(node):
        if isinstance(node, list):
            if node[0] == 'foundry_movement_mode':
                # A conditional cannot be split into host tasks. Keep its actual
                # control flow in Reach; only unconditional settings are tracked.
                if len(node) != 3 or node[2] not in ('default', 'patrol', 'combat', 'berserk'):
                    raise ValueError('Choose a supported literal legacy movement mode')
                a, mode = emit(node[1]), node[2]
                return (f'(begin (ai_berserk {a} {"TRUE" if mode == "berserk" else "FALSE"}) '
                        f'(cs_force_combat_status {a} {dict(default=0, patrol=1, combat=3, berserk=3)[mode]}))')
            if node[0] == 'foundry_deploy_equipment':
                raise ValueError('Targeted equipment must run as a separate Mantini task')
            return '(' + ' '.join(emit(n) for n in node) + ')'
        if node == '%ai%': return actor
        if node == '%ai_object%': return obj
        if node.startswith('"') or not _REFERENCE.fullmatch(node): return node
        kind, name = node[1:-1].split(':', 1)
        if kind == 'point': return quote(point(name))
        if kind == 'get_vehicle_variable': return vehicle(name)
        names = squads(name)
        if len(names) != 1: raise ValueError(f'Custom script binding needs a one-actor squad: {name}')
        return quote(names[0])
    return ' '.join(emit(node) for node in parse(source))


def legacy(source, row):
    """Bind a row's data and translate known vs_* names without executing it."""
    choices = {c.get('index'): c.text or '' for c in row.findall('Choice')}
    params = {'number': row.findtext('Number', ''), 'text': row.findtext('Text', '')}
    if row.get('taskType') == 'Mantini2.MoveTask':
        params['posture'] = row.findtext('PostureType', '')
        params['blocking'] = row.findtext('Blocking', 'True').upper()
        if params['blocking'] not in ('TRUE', 'FALSE'): raise ValueError('Invalid movement blocking flag')
    def binding(token):
        if token.startswith('"'):
            for key, value in params.items():
                if '%' + key + '%' in token:
                    quote(value)
                    token = token.replace('%' + key + '%', value)
            for key, value in choices.items():
                if '%choice' + key + '%' in token:
                    quote(value)
                    token = token.replace('%choice' + key + '%', value)
            return token
        if token.startswith('%') and token.endswith('%') and token[1:-1] in params:
            value = params[token[1:-1]]
            if not value or re.search(r'[\s()";]', value): raise ValueError(f'{token} must be one script token here')
            return value
        if token == '%point%' and row.get('taskType') == 'Mantini2.MoveTask':
            group, name = row.findtext('MovementPointSet', ''), row.findtext('MovementPoint', '')
            return '%point:' + (group + '/' if group else '') + name + '%'
        if re.fullmatch(r'%choice\d+%', token):
            value = choices[token[7:-1]]
            quote(value)
            return value if re.fullmatch(r'[^\s()";]+', value) else quote(value)
        match = re.fullmatch(r'%(point|custom_squad|custom_vehicle_squad|get_vehicle_variable):choice(\d+)%', token)
        if match:
            kind, index = match.groups()
            name = choices[index]
            if kind == 'point':
                group = choices.get(str(int(index)-1), '')
                name = group + '/' + name if group else name
            return '%' + kind + ':' + name + '%'
        return token
    def convert(node):
        if not isinstance(node, list): return binding(node)
        result = [convert(n) for n in node]
        head = result[0]
        if isinstance(head, str) and head.startswith('vs_'):
            function = head[3:]
            if len(result) > 1 and result[1] == '%ai_object%': result[1] = '%ai%'
            if function in {'draw', 'stow'} and len(result) == 2:
                return ['cs_stow', result[1], 'FALSE' if function == 'draw' else 'TRUE']
            if function == 'movement_mode' and len(result) == 3:
                mode = result[2].removeprefix('ai_movement_')
                if mode not in {'default', 'patrol', 'combat', 'berserk'}: raise ValueError(f'No Reach movement equivalent for {mode}')
                return ['foundry_movement_mode', result[1], mode]
            if function == 'equipment' and len(result) == 4:
                return ['foundry_deploy_equipment', *result[1:]]
            if function not in _VS: raise ValueError(f'{head} has no direct Reach equivalent')
            result[0] = 'cs_' + function
        return result
    result = ' '.join(serialize(convert(n)) for n in parse(source))
    references(result)
    return result


def resolve_points(source, resolve):
    def visit(node):
        if isinstance(node, list): return [visit(n) for n in node]
        if node.startswith('%point:') and node.endswith('%'): return '%point:' + resolve(node[7:-1]) + '%'
        return node
    return ' '.join(serialize(visit(node)) for node in parse(source))


def typed(node, target):
    """Keep common script settings in the same state tracking as UI tasks."""
    from mantini_core.mantini_tasks import Task, MOVEMENT_MODES
    if not isinstance(node, list) or not node: return None
    # Explicit unit casts occur in native scripts; preserve expression-valued
    # arguments while still tracking literal settings on the preview actor.
    if len(node) > 1 and node[1] == ['unit', '%ai_object%']: node = [node[0], '%ai_object%', *node[2:]]
    if any(isinstance(n, list) for n in node): return None
    fn, *args = node
    def text(value): return value[1:-1] if value.startswith('"') and value.endswith('"') else value
    def boolean(value):
        if value.upper() not in {'TRUE', 'FALSE'}: raise ValueError('Expected a boolean')
        return value.upper() == 'TRUE'
    try:
        result = None
        if args and re.fullmatch(r'%custom_(?:vehicle_)?squad:[^%]+%', args[0]):
            target = args[0].split(':', 1)[1][:-1]
            args[0] = '%ai%'
        if fn == 'sleep' and len(args) == 1: result = Task('WAIT', ticks=int(args[0]))
        elif fn == 'print' and len(args) == 1: result = Task('PRINT', value=text(args[0]))
        elif fn == 'mantini_object_cleanup' and not args: result = Task('CLEANUP_EXTRAS')
        elif args and args[0] == '%ai_object%':
            if fn == 'unit_set_stance' and len(args) == 2: result = Task('STANCE', target=target, value=text(args[1]))
            elif fn == 'unit_force_reload' and len(args) == 1: result = Task('RELOAD', target=target)
            elif fn == 'unit_stop_custom_animation' and len(args) == 1: result = Task('STOP_ANIMATION', target=target)
            elif fn == 'unit_aim_without_turning' and len(args) == 2: result = Task('AIM_STILL', target=target, enabled=boolean(args[1]))
            elif fn == 'unit_add_equipment' and len(args) == 4 and not boolean(args[3]):
                result = Task('EQUIPMENT_PROFILE', target=target, value=text(args[1]), enabled=boolean(args[2]))
        elif args and args[0] == '%ai%':
            flags = {'cs_walk': 'WALK', 'cs_crouch': 'CROUCH', 'cs_stow': 'STOW', 'cs_lower_weapon': 'LOWER_WEAPON',
                     'cs_vehicle_boost': 'VEHICLE_BOOST', 'ai_braindead': 'BRAINDEAD', 'ai_cannot_die': 'INVULNERABLE',
                     'ai_set_weapon_up': 'WEAPON_UP', 'ai_berserk': 'BERSERK', 'cs_shoot': 'SHOOT'}
            if fn == 'ai_place' and len(args) == 1: result = Task('SPAWN_SQUAD', target=target)
            elif fn in flags and (len(args) == 2 or fn == 'cs_crouch' and len(args) == 3 and args[2] == '0'):
                result = Task(flags[fn], target=target, enabled=boolean(args[1]))
            elif fn == 'cs_force_combat_status' and len(args) == 2: result = Task('COMBAT_STATUS', target=target, number=int(args[1]))
            elif fn == 'foundry_movement_mode' and len(args) == 2:
                mode = args[1].removeprefix('ai_movement_')
                if mode not in MOVEMENT_MODES: raise ValueError(f'No Reach movement equivalent for {mode}')
                result = Task('MOVEMENT_MODE', target=target, value=mode)
            elif fn == 'cs_use_equipment' and len(args) == 3:
                result = Task('USE_EQUIPMENT', target=target, wait=boolean(args[1]), number=float(args[2]))
            elif fn == 'cs_go_to_vehicle' and len(args) in (3, 4) and args[2].startswith('%get_vehicle_variable:'):
                result = Task('GO_TO_VEHICLE', target=target, wait=boolean(args[1]),
                    vehicle=args[2].split(':',1)[1][:-1],seat=text(args[3]) if len(args)==4 else '')
            elif fn == 'foundry_deploy_equipment' and len(args) == 3 and args[2].startswith('%point:'):
                result = Task('EQUIPMENT_TARGET', target=target, wait=boolean(args[1]), point=args[2][7:-1])
            elif fn in {'cs_posture_set', 'ai_activity_set'} and len(args) in (2, 3):
                if fn == 'cs_posture_set' and (len(args) != 3 or boolean(args[2])): return None
                if fn == 'ai_activity_set' and len(args) != 2: return None
                result = Task('POSTURE' if fn == 'cs_posture_set' else 'ACTIVITY', target=target, value=text(args[1]))
            elif fn in {'cs_posture_exit', 'ai_activity_abort'} and len(args) == 1:
                result = Task('POSTURE_EXIT' if fn == 'cs_posture_exit' else 'ACTIVITY_STOP', target=target)
            elif fn == 'cs_move_in_direction' and len(args) == 5:
                result = Task('MOVE_DIRECTION', target=target, wait=boolean(args[1]), direction=float(args[2]),
                              distance=float(args[3]), facing_angle=float(args[4]))
            elif fn in {'cs_go_by', 'cs_go_to_and_face', 'cs_fly_to_and_face', 'cs_go_to_and_posture'} and len(args) in (4, 5) and args[2].startswith('%point:'):
                kind = {'cs_go_by':'GO_BY', 'cs_go_to_and_face':'GO_TO_FACE', 'cs_fly_to_and_face':'FLY_TO_FACE', 'cs_go_to_and_posture':'GO_TO_POSTURE'}[fn]
                if len(args) == 5 and kind not in {'FLY_TO_FACE','GO_BY'}: return None
                if kind != 'GO_TO_POSTURE' and not args[3].startswith('%point:'): return None
                result = Task(kind, target=target, wait=boolean(args[1]), point=args[2][7:-1],
                              value=text(args[3]) if kind == 'GO_TO_POSTURE' else args[4] if kind=='GO_BY' and len(args)==5 else '',
                              facing='' if kind == 'GO_TO_POSTURE' else args[3][7:-1],
                              tolerance=float(args[4]) if kind=='FLY_TO_FACE' and len(args) == 5 else .5)
            elif fn in {'cs_grenade', 'cs_action'} and len(args) == 4 and args[2].startswith('%point:'):
                result = Task('GRENADE' if fn == 'cs_grenade' else 'ACTION_POINT', target=target,
                              wait=boolean(args[1]), point=args[2][7:-1],
                              number=int(args[3]) if fn == 'cs_grenade' else 0,
                              value=args[3] if fn == 'cs_action' else '')
            elif fn in {'cs_go_to', 'cs_fly_to', 'cs_fly_by'} and len(args) in (3, 4) and args[2].startswith('%point:'):
                # GO_TO's fourth argument is throttle, not arrival tolerance.
                result = Task({'cs_go_to': 'GO_TO', 'cs_fly_to': 'FLY_TO', 'cs_fly_by': 'FLY_BY'}[fn], target=target,
                    wait=boolean(args[1]), point=args[2][7:-1], value=args[3] if fn=='cs_go_to' and len(args)==4 else '',
                    tolerance=float(args[3]) if fn!='cs_go_to' and len(args) == 4 else .5)
        if result is not None: result.validate()
        elif fn in {'foundry_movement_mode', 'foundry_deploy_equipment'}:
            raise ValueError(f'{fn} needs a preview actor, literal settings and a point binding where applicable')
        return result
    except (ValueError, OverflowError):
        if fn in {'foundry_movement_mode', 'foundry_deploy_equipment', 'mantini_object_cleanup'}: raise
        return None  # Expressions/variables remain native HaloScript.
