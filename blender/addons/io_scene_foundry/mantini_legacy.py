"""Read Mantini2/Bonobo presets as data; only exact known tasks are translated.

Keep source rows and dependency metadata so unsupported steps survive Save As.
No expressions or task-type templates from a preset are evaluated.
"""
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
import xml.etree.ElementTree as ET

from .mantini_tasks import Task, TaskSet, NamedPoint, Squad, MAX_FILE_BYTES, POINT_TASKS, squad_references


def xml_root(data):
    xml = data.decode('utf-8-sig')
    if '\0' in xml or '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        raise ValueError('Mantini XML must be UTF-8 without entities or a DTD')
    try:
        return ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError('Invalid Mantini XML') from exc


def _bool(value):
    if value.casefold() not in ('true', 'false'):
        raise ValueError('Expected True or False')
    return value.casefold() == 'true'


def _integer(value):
    # Do not truncate fractional or negative values to a different operation.
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError('Expected an integer') from exc
    if not number.is_finite() or number != number.to_integral_value() or abs(number) > 18000:
        raise ValueError('Expected an integer')
    return int(number)


def _reference(group, name):
    return f'{group}/{name}' if group else name


def _unsupported(row, reason):
    name = row.get('displayName') or row.get('taskName') or row.get('TaskTypeID') or 'Unknown task'
    return Task('UNSUPPORTED', note=f'{name}: {reason}'[:1024], legacy_xml=ET.tostring(row, encoding='unicode'))


def _old(row):
    if row.findtext('StartScript') or row.findtext('EndScript'):
        return [_unsupported(row, 'custom start/end scripts require manual replacement')]
    script = row.findtext('ScriptCommand', '').strip().replace('%ai_object%', '%ai%')
    choices = {c.get('index'): c.text or '' for c in row.findall('Choice')}
    def c(index): return choices[str(index)]
    def point(index): return _reference(c(index), c(index + 1))
    if row.get('taskType') == 'Mantini2.AnimationTask' and not script:
        return [Task('ANIMATION', animation=row.findtext('Animation', ''), graph=row.findtext('AnimationGraphPath', ''))]
    if row.get('taskType') == 'Mantini2.MoveTask' and not script:
        movement = row.findtext('MovementTypeScript', '').strip()
        preamble = row.findtext('MovementTypeStartScript', '').strip()
        starts = {'': [], '(vs_walk %ai% FALSE)': [Task('WALK', enabled=False)],
                  '(vs_walk %ai% FALSE)(vs_draw %ai%)': [Task('WALK', enabled=False), Task('STOW', enabled=False)]}
        movement = movement.replace('%ai_object%', '%ai%')
        movements = {'(vs_go_to %ai% %blocking% %point%)': 'GO_TO',
                     '(vs_fly_to %ai% %blocking% %point%)': 'FLY_TO',
                     '(vs_go_to_and_posture %ai% %blocking% %point% "%posture%")': 'GO_TO_POSTURE'}
        if movement in movements and preamble in starts:
            return [Task('CROUCH', enabled=_bool(row.findtext('Crouch', 'False'))),
                    Task('LOWER_WEAPON', enabled=_bool(row.findtext('WeaponDown', 'False'))),
                    *starts[preamble], Task(movements[movement], wait=_bool(row.findtext('Blocking', 'True')),
                        value=row.findtext('PostureType', '') if movements[movement] == 'GO_TO_POSTURE' else '',
                        point=_reference(row.findtext('MovementPointSet', ''), row.findtext('MovementPoint', '')))]
        return [_unsupported(row, 'unknown movement template; choose a supported movement task')]
    if script == '(sleep %number%)':
        if row.findtext('IsRealNumber', 'False').lower() != 'false':
            raise ValueError('Sleep must use integer ticks')
        return [Task('WAIT', ticks=_integer(row.findtext('Number', '')))]
    if script == '(print "%text%")':
        return [Task('PRINT', value=row.findtext('Text', ''))]
    if script == '(vs_teleport %ai% %point:choice1% %point:choice3%)':
        return [Task('TELEPORT', point=point(0), facing=point(2))]
    if script == '(vs_go_by %ai% TRUE %point:choice1% %point:choice3%)':
        return [Task('GO_BY', point=point(0), facing=point(2), wait=True)]
    if script == '(vs_move_in_direction %ai% TRUE %choice0% %choice1% %choice2%)':
        return [Task('MOVE_DIRECTION', direction=float(c(0)), distance=float(c(1)), facing_angle=float(c(2)), wait=True)]
    for template, kind in (
        ('(vs_aim %ai% TRUE %point:choice1%)', 'AIM'),
        ('(vs_face %ai% TRUE %point:choice1%)', 'FACE'),
        ('(vs_shoot_point %ai% TRUE %point:choice1%)', 'SHOOT_POINT'),
    ):
        if script == template: return [Task(kind, point=point(0))]
    for template, kind in (
        ('(vs_crouch %ai% %choice0%)', 'CROUCH'),
        ('(vs_walk %ai% %choice0%)', 'WALK'),
        ('(vs_vehicle_boost %ai% %choice0%)', 'VEHICLE_BOOST'),
        ('(unit_aim_without_turning %ai% %choice0%)', 'AIM_STILL'),
        ('(ai_cannot_die %ai% %choice0%)', 'INVULNERABLE'),
    ):
        if script == template: return [Task(kind, enabled=_bool(c(0)))]
    for template, kind in (
        ('(ai_activity_set %ai% "%choice0%")', 'ACTIVITY'),
        ('(vs_posture_set %ai% %choice0% FALSE)', 'POSTURE'),
    ):
        if script == template: return [Task(kind, value=c(0))]
    simple = {
        '(vs_aim_player %ai% FALSE)': 'STOP_AIM',
        '(vs_shoot %ai% FALSE)(vs_aim_player %ai% FALSE)': 'STOP_SHOOT',
        '(vs_posture_exit %ai%)': 'POSTURE_EXIT', '(unit_force_reload %ai%)': 'RELOAD',
        '(ai_activity_abort %ai%)': 'ACTIVITY_STOP', '(vs_stow %ai%)': 'STOW',
    }
    if script in simple: return [Task(simple[script])]
    if script == '(object_set_shield_stun_infinite %ai%)(object_set_shield %ai% %number%)':
        return [Task('SHIELD', number=float(row.findtext('Number', '')))]
    if script == '(ai_vehicle_exit %ai%)(sleep 60)':
        return [Task('EXIT_VEHICLE'), Task('WAIT', ticks=60)]
    if script == '(ai_place %custom_vehicle_squad:choice0%)(mantini_set_vehicle_object %custom_vehicle_squad:choice0%)%register_vehicle_variable:choice0%':
        return [Task('SPAWN_SQUAD', target=c(0))]
    if script == '(ai_place %custom_squad:choice0%)(mantini_set_object %custom_squad:choice0%)(ai_braindead %custom_squad:choice0% TRUE)':
        return [Task('SPAWN_SQUAD', target=c(0)), Task('BRAINDEAD', target=c(0))]
    if script == '(object_teleport_to_ai_point %get_vehicle_variable:choice0% %point:choice2%)':
        return [Task('TELEPORT_VEHICLE', target=c(0), point=point(1))]
    if script == '(object_teleport_to_ai_point %custom_squad:choice0% %point:choice2%)':
        return [Task('TELEPORT', target=c(0), point=point(1))]
    if script == '(vs_go_to_vehicle %ai% TRUE %get_vehicle_variable:choice0% "%choice1%")':
        return [Task('ENTER_VEHICLE', vehicle=c(0), seat=c(1), wait=True)]
    if script == '(ai_vehicle_enter_immediate %custom_squad:choice0% %get_vehicle_variable:choice1% %choice2%)':
        return [Task('ENTER_IMMEDIATE', target=c(0), vehicle=c(1), seat=c(2), wait=True)]
    if script == '(unit_enter_vehicle %ai% %get_vehicle_variable:choice0% "%choice1%")(sleep 60)(unit_board_vehicle %ai% %choice2%)':
        return [Task('ENTER_UNIT', vehicle=c(0), seat=c(1)), Task('WAIT', ticks=60),
                Task('BOARD_VEHICLE', vehicle=c(0), seat=c(2), wait=True)]
    if script == '(ai_braindead %custom_squad:choice0% %choice1%)':
        return [Task('BRAINDEAD', target=c(0), enabled=_bool(c(1)))]
    if script == '(ai_set_weapon_up %custom_squad:choice0% TRUE)(ai_braindead %custom_squad:choice0% FALSE)(ai_magically_see %custom_squad:choice0% %ai%)(vs_shoot %custom_squad:choice0% TRUE %ai%)':
        return [Task('WEAPON_UP', target=c(0)), Task('BRAINDEAD', target=c(0), enabled=False),
                Task('SEE_SQUAD', target=c(0), other='User Squad'), Task('SHOOT_SQUAD', target=c(0), other='User Squad')]
    if row.get('taskType') == 'Mantini2.MoveTask' or any(word in script for word in ('vs_go_', 'vs_move_', 'vs_action', 'vs_grenade', 'vs_melee', 'vs_player_melee', 'vs_smash', 'vs_equipment')):
        reason = 'blocking movement/action needs a persistent command-script runner'
    elif any(word in script for word in ('custom_squad', 'vehicle', 'register_vehicle')):
        reason = 'requires additional squad or vehicle instances'
    elif 'vs_movement_mode' in script:
        reason = 'Reach has no matching movement-mode command'
    else:
        reason = 'no verified Reach translation for this command'
    return [_unsupported(row, reason)]


def _bonobo(row):
    kind = row.get('TaskTypeID', '')
    args = {a.get('ArgumentIndex'): a.text or '' for a in row.findall('./ArgumentValueCollection/ArgumentValue')}
    def a(index): return args[str(index)]
    if kind == 'sleep': return [Task('WAIT', ticks=_integer(a(0)))]
    if kind == 'test':
        value = a(0)
        if len(value) > 1 and value[0] == value[-1] == '"': value = value[1:-1]
        return [Task('PRINT', value=value)]
    target = args.get('0', '')
    def make(kind, **kwargs): return Task(kind, target=target, **kwargs)
    if kind == 'playAnimation': return [make('ANIMATION', animation=a(2), graph=args.get('1', ''))]
    if kind == 'moveToPoint': return [make('GO_TO', point=_reference(a(1), a(2)), wait=True)]
    if kind == 'moveInDirection':
        return [make('MOVE_DIRECTION', direction=float(a(1)), distance=float(a(2)), facing_angle=float(a(3)), wait=True)]
    if kind in ('teleportToPoint', 'facePoint', 'aimAtPoint'):
        return [make({'teleportToPoint': 'TELEPORT', 'facePoint': 'FACE', 'aimAtPoint': 'AIM'}[kind], point=_reference(a(1), a(2)))]
    if kind in ('aiSetTeam', 'unitSetStance'):
        # Stance strings have a different meaning from AI postures; do not guess.
        if kind == 'aiSetTeam': return [make('TEAM', value=a(1).lower())]
    if kind in ('aiCannotDie', 'aiBraindead', 'walk'):
        return [make({'aiCannotDie': 'INVULNERABLE', 'aiBraindead': 'BRAINDEAD', 'walk': 'WALK'}[kind], enabled=_bool(a(1)))]
    if kind == 'forceCombatStatus': return [make('COMBAT_STATUS', number=_integer(a(1)))]
    if kind == 'setObjective': return [make('SET_OBJECTIVE', objective=a(1))]
    if kind == 'aiSetTask': return [make('SET_TASK', objective=a(1), scenario_task=a(2))]
    if kind == 'facePlayer': return [make('FACE_PLAYER')]
    if kind == 'shootSwitch' and not _bool(a(1)): return [make('STOP_SHOOT')]
    if kind == 'exitVehicle': return [make('EXIT_VEHICLE', seat=args.get('1', ''))]
    if kind in ('enterVehicle', 'enterVehicleManual', 'goToVehicle'):
        if a(1) != a(2): return [_unsupported(row, 'vehicle and spawn-point bindings disagree; choose the intended vehicle')]
        return [make('ENTER_VEHICLE', vehicle=a(1), seat=a(3), wait=kind == 'goToVehicle')]
    if kind == 'enterVehicleImmediate': return [make('ENTER_IMMEDIATE', vehicle=a(1), seat=a(2), wait=True)]
    if kind in ('vehicleLoadMagic', 'vehicleLoadMagicAuto'):
        return [make('LOAD_VEHICLE', vehicle=a(1), seat=a(2), wait=True)]
    if kind == 'vehicleUnload': return [make('UNLOAD_VEHICLE', seat=a(1))]
    if kind == 'reserveVehicleSeat': return [make('RESERVE_SEAT', seat=a(1), enabled=_bool(a(2)))]
    if kind == 'reserveVehicle': return [make('RESERVE_VEHICLE', enabled=_bool(a(1)))]
    if kind == 'vehicleHover': return [make('VEHICLE_HOVER', enabled=_bool(a(1)))]
    if kind == 'unitOpen': return [make('VEHICLE_OPEN')]
    if kind == 'aiMagicallySee': return [make('SEE_SQUAD', other=a(1))]
    if kind == 'shootTarget': return [make('SHOOT_SQUAD', other=a(1))]
    if kind == 'aiEnterSquadVehicles': return [make('ENTER_VEHICLE', vehicle=target)]
    if kind == 'boardVehicle': return [make('BOARD_VEHICLE', vehicle=a(1), seat=a(3), wait=True)]
    reason = ('requires a scenario objective/task binding' if kind in ('aiSetTask', 'setObjective')
              else 'requires additional squad or vehicle instances' if any(s in kind.lower() for s in ('vehicle', 'magically', 'target'))
              else 'blocking movement/action needs a persistent command-script runner' if any(s in kind.lower() for s in ('move', 'goto', 'grenade', 'action', 'pause'))
              else 'no verified Reach translation for this task')
    return [_unsupported(row, reason)]


def _points(root):
    result = []
    old = root.tag != 'PointSet' or root.get('Name') is None
    sets = root.findall('./MapInfo/PointSets/PointSet') if root.tag == 'TaskSet' else [root]
    for group in sets:
        name = group.get('name') if old else group.get('Name')
        rows = group.findall('Point') if old else group.findall('./PointCollection/Point')
        for row in rows:
            coordinates = {key: float(row.findtext(key.title(), '0') if old else row.get(key.title(), '0'))
                           for key in ('x', 'y', 'z', 'yaw', 'pitch', 'roll')}
            point = NamedPoint(_reference(name or '', row.get('name' if old else 'Name', '')), **coordinates)
            point.validate()
            result.append(point)
    return result


def _tag_path(value, extension):
    value = (value or '').replace('\\', '/').strip()
    return value + '.' + extension if value and not value.lower().endswith('.' + extension) else value


def import_squads(tasks, map_xml='', resources=()):
    """Resolve only referenced definitions; never invent a character or vehicle."""
    from .remote_mantini import TEAMS
    wanted = {name for t in tasks for name in squad_references(t) if name and name != 'User Squad'}
    explicit_spawns = {t.target for t in tasks if t.kind == 'SPAWN_SQUAD'}
    definitions, notes = {}, []
    def add(squad):
        if squad.name not in wanted: return
        squad.validate()
        if squad.name in definitions:
            definitions[squad.name] = Squad(squad.name, ready=False)
            notes.append(f'Ambiguous legacy squad {squad.name}; configure its setup explicitly.')
        else: definitions[squad.name] = squad
    for xml in resources:
        try:
            root = xml_root(xml.encode('utf8'))
            if root.tag != 'Squad': raise ValueError('Not a squad definition')
            name = root.get('Name', '')
            if name not in wanted: continue
            point = root.find('StartingPoint')
            coords = {key: float(point.get(key.title(), '0')) if point is not None else 0
                      for key in ('x', 'y', 'z', 'yaw', 'pitch', 'roll')}
            add(Squad(name, _tag_path(root.findtext('CharacterTagPath'), 'character'),
                _tag_path(root.findtext('PrimaryWeaponTagPath'), 'weapon'),
                _tag_path(root.findtext('SecondaryWeaponTagPath'), 'weapon'),
                root.findtext('ActorVariant') or '', (root.findtext('Team') or 'default').lower(),
                _tag_path(root.findtext('VehicleTagPath'), 'vehicle'), root.findtext('VehicleVariant') or '',
                _integer(root.findtext('Count', '1')), **coords,
                from_camera=_bool(root.findtext('UseCameraAsStartingPoint', 'False')),
                auto_spawn=name not in explicit_spawns))
        except (ValueError, TypeError) as exc:
            notes.append(f'Legacy squad needs configuration: {exc}')
    if map_xml:
        root = xml_root(map_xml.encode('utf8'))
        characters = [r.text or '' for r in root.findall('./CharacterPalette/Character')]
        weapons = [r.text or '' for r in root.findall('./WeaponPalette/Weapon')]
        def palette(values, index, extension):
            number = _integer(index)
            if number == -1: return ''
            if not 0 <= number < len(values): raise ValueError('Legacy palette index is out of range')
            return _tag_path(values[number], extension)
        for row in root.findall('./Squads/Squad'):
            name = row.get('name', '').removeprefix('mantini_squad_').removeprefix('mantini_vehicle_')
            if name not in wanted: continue
            try:
                point = row.find('StartingPoint')
                coords = {key: float(point.findtext(key.title(), '0')) if point is not None else 0
                          for key in ('x', 'y', 'z', 'yaw', 'pitch', 'roll')}
                team = _integer(row.findtext('Team', '0'))
                if not 0 <= team < len(TEAMS): raise ValueError('Unknown legacy team')
                # Mantini2 did not serialize vehicle tag/variant fields. Keep
                # the missing vehicle visible instead of guessing from a name.
                vehicle_missing = row.get('name', '').startswith('mantini_vehicle_')
                add(Squad(name, palette(characters, row.findtext('CharacterType', '-1'), 'character'),
                    palette(weapons, row.findtext('InitialWeapon', '-1'), 'weapon'),
                    variant=row.findtext('Variant') or '', team=TEAMS[team], count=_integer(row.findtext('Count', '1')),
                    **coords, auto_spawn=name not in explicit_spawns, ready=not vehicle_missing))
            except (ValueError, TypeError) as exc:
                notes.append(f'Configure {name}: {exc}')
    for name in sorted(wanted - definitions.keys()):
        definitions[name] = Squad(name, ready=False, auto_spawn=name not in explicit_spawns)
    return tuple(definitions.values()), tuple(notes)


def upgrade(task_set):
    """Explicitly retranslate retained unsupported rows, preserving user edits."""
    tasks, boundaries, upgraded = [], [], set()
    for task in task_set.tasks:
        boundaries.append(len(tasks))
        if task.kind != 'UNSUPPORTED' or not task.legacy_xml:
            tasks.append(task)
            continue
        root = xml_root(task.legacy_xml.encode('utf8'))
        converted = (_bonobo if root.get('TaskTypeID') else _old)(root)
        for item in converted: item.validate()
        upgraded.update(range(len(tasks), len(tasks) + len(converted)))
        tasks.extend(replace(t, legacy_xml=task.legacy_xml) for t in converted)
    imported, notes = import_squads(tasks, task_set.legacy_map_xml, task_set.legacy_squads)
    points = {p.name: p for p in task_set.points}
    point_notes = []
    if task_set.source:
        for point in _library_points(Path(task_set.source), tasks, point_notes):
            points.setdefault(point.name, point)  # Preserve the user's coordinates.
    resolved = _resolve_points(tasks, tuple(points.values()), old=True)
    tasks = [resolved[index] if index in upgraded else task for index, task in enumerate(tasks)]
    existing = {s.name: s for s in task_set.squads}
    for squad in imported: existing.setdefault(squad.name, squad)
    result = replace(task_set, tasks=tuple(tasks), loop_start=boundaries[task_set.loop_start], points=tuple(points.values()),
                     squads=tuple(existing.values()), import_notes=tuple(dict.fromkeys((*task_set.import_notes, *notes, *point_notes))))
    result.validate()
    return result


def _resolve_points(tasks, points, *, old):
    available = {p.name for p in points}
    def resolve(name):
        if not name or name in available or not old: return name
        matches = [p for p in available if p.rsplit('/', 1)[-1] == name.rsplit('/', 1)[-1]]
        return matches[0] if len(matches) == 1 else name
    # Bonobo stores explicit set/point bindings; only Mantini2 used bare names.
    return [replace(t, point=resolve(t.point), facing=resolve(t.facing))
            if old and (not t.legacy_xml or 'TaskTypeID=' not in t.legacy_xml) else t for t in tasks]


def _library_points(path, tasks, notes):
    """Resolve sibling point-set files by matching stems, never by joining input."""
    wanted = {name.split('/')[0].casefold() for t in tasks if t.kind in POINT_TASKS
              for name in (t.point, t.facing) if '/' in name}
    points = []
    for file in sorted((Path(path).parent.parent / 'point_sets').glob('*.xml')):
        if file.stem.casefold() not in wanted or file.is_symlink(): continue
        try:
            with file.open('rb') as stream: content = stream.read(MAX_FILE_BYTES + 1)
            if len(content) > MAX_FILE_BYTES: raise ValueError('Point set exceeds 1 MiB')
            points.extend(_points(xml_root(content)))
        except (OSError, ValueError) as exc:
            notes.append(f'Could not read point set {file.name}: {exc}')
    return points


def read_legacy(path, data):
    root = xml_root(data)
    if root.tag != 'TaskSet': raise ValueError('Not a Mantini task set')
    old = root.find('Tasks') is not None
    if old == (root.find('TaskCollection') is not None):
        raise ValueError('Task set must contain exactly one legacy task collection')
    rows = root.findall('./Tasks/Task' if old else './TaskCollection/Task')
    tasks, notes = [], []
    original_indices = []
    for row in rows:
        original_indices.append(len(tasks))
        try:
            converted = (_old if old else _bonobo)(row)
            raw = ET.tostring(row, encoding='unicode')
            converted = [replace(t, legacy_xml=raw) for t in converted]
            for task in converted: task.validate()
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            converted = [_unsupported(row, f'invalid or incomplete parameters ({exc})')]
        tasks.extend(converted)
    points = _points(root) if old else []
    squads = []
    if not old:
        # Read only sibling project-library files. A task's group string is never
        # treated as a filesystem path, so it cannot escape the preset library.
        points.extend(_library_points(path, tasks, notes))
        # Carry unresolved squad definitions through Save As for a later import,
        # without spawning or binding them to unrelated actors in the game.
        arguments = {(value.text or '').casefold() for row in rows
                     for value in row.findall('./ArgumentValueCollection/ArgumentValue')}
        for file in sorted((Path(path).parent.parent / 'squads').glob('*.xml')):
            if file.stem.casefold() not in arguments or file.is_symlink(): continue
            try:
                with file.open('rb') as stream: content = stream.read(MAX_FILE_BYTES + 1)
                if len(content) > MAX_FILE_BYTES: raise ValueError('Squad exceeds 1 MiB')
                squad = xml_root(content)
                if squad.tag != 'Squad': raise ValueError('Not a Mantini squad')
                squads.append(ET.tostring(squad, encoding='unicode'))
            except (OSError, ValueError) as exc:
                notes.append(f'Could not preserve squad {file.name}: {exc}')
    # Old Mantini looked points up by name, even if the UI stored an empty or
    # outdated set name. Resolve only an unambiguous match; never pick arbitrarily.
    tasks = _resolve_points(tasks, points, old=old)
    loop_start = 0
    if not old:
        original_start = _integer(root.get('LoopIndex', '0'))
        if not 0 <= original_start < len(original_indices):
            raise ValueError('Legacy LoopIndex is outside the task list')
        loop_start = original_indices[original_start]
    map_info = root.find('MapInfo')
    scenario = map_info.get('scenarioTagPath', '') if map_info is not None else ''
    if scenario: notes.append('Original scenario is retained for reference; map loading remains explicit.')
    if any(t.kind == 'UNSUPPORTED' for t in tasks):
        notes.append('Unsupported rows retain their original XML and arguments when saved.')
    map_xml = ET.tostring(map_info, encoding='unicode') if map_info is not None else ''
    definitions, squad_notes = import_squads(tasks, map_xml, squads)
    return TaskSet(root.get('name') or root.get('Name') or Path(path).stem,
                   root.get('category', 'Legacy'), tuple(tasks), source=str(path),
                   loop_start=loop_start, points=tuple(points), scenario=scenario,
                   description=root.get('description', ''),
                   character_filter=tuple(c.text or '' for c in root.findall('./CharacterFilters/CharacterFilter')),
                   import_notes=tuple(notes) + squad_notes,
                   legacy_map_xml=map_xml, legacy_squads=tuple(squads), squads=definitions)
