"""Bonobo XML interchange and personal/shared libraries; no game commands.

Native serializers read only their known elements. Our optional, fingerprinted
extension preserves Foundry playback options until the native XML is edited.
"""
from dataclasses import asdict, dataclass, replace
import getpass
import hashlib
import json
from pathlib import Path
import re
import uuid
import xml.etree.ElementTree as ET

from mantini_core.mantini_tasks import MAX_FILE_BYTES, Task, NamedPoint, Squad, POINT_TASKS, squad_references, referenced_squads, USER_SQUAD_COPIES
from mantini_core.mantini_legacy import xml_root

KINDS = {'TASKS': ('task_sets', 'TaskSet'), 'POINTS': ('point_sets', 'PointSet'), 'SQUADS': ('squads', 'Squad')}
EXTENSION = '{urn:foundry:mantini:1}Data'
ET.register_namespace('foundry', 'urn:foundry:mantini:1')


def filename(name):
    if (not isinstance(name, str) or not name.strip() or len(name) > 100
            or name != name.strip() or name.endswith('.') or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(10)), *(f'LPT{i}' for i in range(10))}):
        raise ValueError(f'Choose a valid Windows library name: {name!r}')
    return name + '.xml'


def checked(path):
    path = Path(path).absolute()
    if path.resolve() != path: raise ValueError(f'Library path redirects through a link: {path}')
    return path


def read_bytes(path):
    path = checked(path)
    with path.open('rb') as stream: data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES: raise ValueError(f'{path.name} exceeds 1 MiB')
    return data


def roots(project):
    project = Path(project).resolve()
    username = getpass.getuser()
    filename(username)
    personal = project / 'user/profiles' / username
    result = [('PERSONAL', checked(personal / 'mantini')), ('SHARED', checked(project / 'user/all/mantini'))]
    subscriptions = personal / 'subscribed.groups.xml'
    if subscriptions.exists():
        root = xml_root(read_bytes(subscriptions))
        for row in root.findall('subscribedGroup'):
            name = row.get('name', '')
            filename(name)
            entry = ('Group: ' + name, checked(project / 'user/groups' / name / 'mantini'))
            if entry not in result: result.append(entry)
    return result


@dataclass(frozen=True)
class Entry:
    kind: str
    scope: str
    name: str
    path: Path


def catalog(project, kind):
    folder, tag = KINDS[kind]
    result, errors = [], []
    for scope, base in roots(project):
        for path in sorted((base / folder).glob('*.xml')):
            try:
                root = xml_root(read_bytes(path))
                if root.tag != tag: raise ValueError('Wrong library type')
                name = root.get('Name', '')
                filename(name)
                result.append(Entry(kind, scope, name, path))
            except (OSError, ValueError) as exc: errors.append(f'{path.name}: {exc}')
    return result, errors


def resource_roots(path):
    """Prefer siblings, then shared/personal/subscribed libraries in this project."""
    base = Path(path).absolute().parent.parent
    result = [base]
    for parent in base.parents:
        if parent.name.lower() == 'user':
            for _, root in roots(parent.parent):
                if root not in result: result.append(root)
            break
    return result


def find_resource(path, kind, name):
    filename(name)  # Never interpret XML names as paths.
    folder, tag = KINDS[kind]
    for base in resource_roots(path):
        matches = []
        for file in (base / folder).glob('*.xml'):
            if file.stem.casefold() != name.casefold(): continue
            root = xml_root(read_bytes(file))
            if root.tag == tag and root.get('Name', '').casefold() == name.casefold(): matches.append(file)
        if len(matches) > 1: raise ValueError(f'Ambiguous {kind.lower()} library: {name}')
        if matches: return matches[0]
    raise ValueError(f'Missing {kind.lower()} library: {name}')


def dependency_bytes(path, kind, name):
    try:
        return read_bytes(find_resource(path, kind, name))
    except ValueError as exc:
        if kind != 'SQUADS' or name not in USER_SQUAD_COPIES or str(exc) != f'Missing squads library: {name}':
            raise
        return squad_xml(Squad(name, inherit_user=True))


def fingerprint(root):
    def tree(row):
        children = [tree(c) for c in row if c.tag != EXTENSION]
        return row.tag, sorted(row.attrib.items()), (row.text or '') if not children else '', children
    return hashlib.sha256(json.dumps(tree(root), ensure_ascii=False).encode('utf-8')).hexdigest()


def extension(root):
    row = root.find(EXTENSION)
    if row is None or row.get('version') != '1' or row.get('native_sha256') != fingerprint(root): return None
    doc = json.loads(row.text or '{}')
    if not isinstance(doc, dict): raise ValueError('Invalid Foundry XML metadata')
    return doc


def xml_bytes(root, extra=None):
    if extra is not None:
        row = ET.SubElement(root, EXTENSION, version='1', native_sha256=fingerprint(root))
        row.text = json.dumps(extra, ensure_ascii=False, separators=(',', ':'))
    ET.indent(root, space='  ')
    data = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    if len(data) > MAX_FILE_BYTES: raise ValueError('Export exceeds 1 MiB')
    xml_root(data)  # Reject XML control characters before any destination changes.
    return data


def number(value): return repr(float(value))
def boolean(value): return 'True' if value else 'False'


def tag_path(value, suffix):
    value = value.strip().replace('/', '\\')
    if value.lower().endswith('.' + suffix): value = value[:-len(suffix)-1]
    if value and (value.startswith('\\') or ':' in value or '..' in value.split('\\')):
        raise ValueError('Bonobo tags must be relative to the project tags folder')
    return value


def point_xml(name, points):
    filename(name)
    root = ET.Element('PointSet', Name=name)
    collection = ET.SubElement(root, 'PointCollection')
    if not points: raise ValueError('Choose a populated point set')
    seen = set()
    for p in points:
        p.validate()
        group, sep, local = p.name.partition('/')
        if not sep or group != name or not local or not local[0].isalpha() or not all(c.isalnum() or c == '_' for c in local):
            raise ValueError('Bonobo points need set/point names; point names start with a letter and contain letters, numbers or underscores')
        if local.casefold() in seen: raise ValueError('Point names must be unique')
        seen.add(local.casefold())
        if not p.ready or p.from_camera or p.use_scenario:
            raise ValueError(f'{p.name}: confirm manual coordinates before exporting to Bonobo')
        ET.SubElement(collection, 'Point', Name=local, **{k.title(): number(getattr(p, k)) for k in ('x', 'y', 'z', 'yaw', 'pitch', 'roll')})
    return xml_bytes(root, {'exact_points': [p.name for p in points if p.use_xyz],
                            'point_frames': {p.name: {key:getattr(p,key) for key in ('space','object_name','marker','actor_index','follow')} for p in points if p.space != 'WORLD'}})


def squad_xml(squad):
    squad.validate()
    filename(squad.name)
    if not squad.ready or not (squad.character or squad.vehicle or squad.inherit_user): raise ValueError(f'Configure squad {squad.name} before exporting')
    root = ET.Element('Squad', Name=squad.name)
    for key, value in (
        ('ActorVariant', squad.variant), ('CharacterTagPath', tag_path(squad.character, 'character')), ('Count', str(squad.count)),
        ('PrimaryWeaponTagPath', tag_path(squad.weapon, 'weapon')), ('SecondaryWeaponTagPath', tag_path(squad.secondary_weapon, 'weapon')),
        ('StartingLocationName', 'origin'), ('Team', squad.team), ('UseCameraAsStartingPoint', boolean(squad.from_camera).lower()),
        ('VehicleTagPath', tag_path(squad.vehicle, 'vehicle')), ('VehicleVariant', squad.vehicle_variant)):
        ET.SubElement(root, key).text = value
    ET.SubElement(root, 'StartingPoint', **{k.title(): number(getattr(squad, k)) for k in ('x', 'y', 'z', 'yaw', 'pitch', 'roll')})
    return xml_bytes(root, {'auto_spawn': squad.auto_spawn, 'use_xyz': squad.use_xyz,
                            'space': squad.space, 'object_name': squad.object_name, 'marker': squad.marker,
                            'actor_index': squad.actor_index, 'follow': squad.follow, 'inherit_user': squad.inherit_user})


def _point(value):
    group, sep, name = value.partition('/')
    if not sep or not name or '/' in name: raise ValueError(f'Choose a set/point reference: {value}')
    filename(group)
    return group, name


def _integer(value):
    if int(value) != value: raise ValueError('Bonobo requires a whole number for this argument')
    return str(int(value))


def native_task(task, graph_resolver=None):
    t, k = task, task.kind
    if t.start_script.strip() or t.end_script.strip():
        raise ValueError('Bonobo task XML has no start/end script hooks; save this set as Foundry JSON')
    if t.legacy_xml and k != 'UNSUPPORTED':
        from mantini_core.mantini_legacy import _bonobo
        original = xml_root(t.legacy_xml.encode('utf-8'))
        if original.tag == 'Task' and original.get('TaskTypeID'):
            try: converted = _bonobo(original)
            except (KeyError, ValueError, TypeError): converted = []
            # Several native IDs share one Foundry operation but retain extra
            # native parameters. Preserve the exact row until it is edited.
            if len(converted) == 1 and replace(converted[0], legacy_xml='', note='') == replace(t, legacy_xml='', note=''):
                return original
    target, enabled = t.target, boolean(t.enabled).upper()
    simple = {
        'WAIT': ('sleep', (str(t.ticks),)), 'PRINT': ('test', ('"' + t.value + '"',)),
        'TEAM': ('aiSetTeam', (target, t.value)), 'STANCE': ('unitSetStance', (target, t.value)),
        'INVULNERABLE': ('aiCannotDie', (target, enabled)), 'BRAINDEAD': ('aiBraindead', (target, enabled)),
        'WALK': ('walk', (target, enabled)), 'SHOOT': ('shootSwitch', (target, enabled)),
        'FACE_PLAYER': ('facePlayer', (target,)), 'EXIT_VEHICLE': ('exitVehicle', (target, t.seat)),
        'SET_OBJECTIVE': ('setObjective', (target, t.objective)), 'SET_TASK': ('aiSetTask', (target, t.objective, t.scenario_task)),
        'ENTER_IMMEDIATE': ('enterVehicleImmediate', (target, t.vehicle, t.seat)),
        'LOAD_VEHICLE': ('vehicleLoadMagic', (target, t.vehicle, t.seat)),
        'UNLOAD_VEHICLE': ('vehicleUnload', (target, t.seat)), 'RESERVE_SEAT': ('reserveVehicleSeat', (target, t.seat, enabled)),
        'RESERVE_VEHICLE': ('reserveVehicle', (target, enabled)), 'VEHICLE_HOVER': ('vehicleHover', (target, enabled)),
        'VEHICLE_OPEN': ('unitOpen', (target,)), 'SEE_SQUAD': ('aiMagicallySee', (target, t.other)),
        'SHOOT_SQUAD': ('shootTarget', (target, t.other)), 'DEBUG_NAMES': ('showObjectNames', (enabled, boolean(bool(t.number)).upper())),
    }
    if k in simple: kind, args = simple[k]
    elif k in {'ANIMATION', 'ANIMATION_LOOP'}:
        graph = t.graph or (graph_resolver(t) if graph_resolver else '')
        if not graph: raise ValueError('Animation XML needs a graph; refresh the character or set the task graph')
        kind, args = ('playAnimationLoop' if k == 'ANIMATION_LOOP' else 'playAnimation'), (target, tag_path(graph, 'model_animation_graph'), t.animation)
    elif k in {'TELEPORT', 'FACE', 'AIM', 'GO_TO', 'GRENADE', 'ACTION_POINT', 'GO_BY', 'GO_TO_FACE'}:
        kind = {'TELEPORT': 'teleportToPoint', 'FACE': 'facePoint', 'AIM': 'aimAtPoint', 'GO_TO': 'moveToPointUB',
                'GRENADE': 'throwGrenade', 'ACTION_POINT': 'actionAtPoint', 'GO_BY': 'moveByPoint', 'GO_TO_FACE': 'goToAndFace'}[k]
        if k in {'GO_TO','GO_BY'} and t.value: raise ValueError('Near-goal throttle needs Foundry JSON; Bonobo XML has no field for it')
        args = (target, *_point(t.point))
        if k == 'GO_TO': args += (boolean(t.wait),)
        if k == 'GRENADE': args += (_integer(t.number),)
        if k == 'ACTION_POINT': args += (t.value,)
        if k in {'GO_BY', 'GO_TO_FACE'}: args += _point(t.facing)
    elif k == 'MOVE_DIRECTION':
        if t.facing_angle not in (0, 90, 180, -90): raise ValueError('Bonobo directional facing must be 0, 90, 180 or -90 degrees')
        kind, args = ('moveInDirection' if t.wait else 'moveInDirectionUnblocked'), (target, _integer(t.direction), _integer(t.distance), _integer(t.facing_angle))
    elif k in {'COMBAT_STATUS', 'PAUSE_ACTOR'}:
        kind, args = ('forceCombatStatus' if k == 'COMBAT_STATUS' else 'aiPause'), (target, _integer(t.number))
    elif k == 'GO_TO_VEHICLE':
        if not t.wait: raise ValueError('Nonblocking command-script vehicle entry needs Foundry JSON')
        kind, args = 'goToVehicle', (target, t.vehicle, t.vehicle+'/origin', t.seat)
    elif k == 'ENTER_VEHICLE':
        kind, args = ('goToVehicle' if t.wait else 'enterVehicleManual'), (target, t.vehicle, t.vehicle + '/origin', t.seat)
    elif k == 'BOARD_VEHICLE' and t.legacy_xml:
        if t.value: raise ValueError('Automatic boarding-seat approach needs Foundry JSON; clear Boarding Seat to export a board-only step')
        original = xml_root(t.legacy_xml.encode('utf-8'))
        arg = original.find("./ArgumentValueCollection/ArgumentValue[@ArgumentIndex='2']")
        if original.get('TaskTypeID') != 'boardVehicle' or arg is None: raise ValueError('Board Vehicle XML needs its original boarding seat')
        kind, args = 'boardVehicle', (target, t.vehicle, arg.text or '', t.seat)
    else:
        raise ValueError(f'{t.label}: no Bonobo XML equivalent; keep this set in Foundry JSON')
    row = ET.Element('Task', TaskTypeID=kind)
    values = ET.SubElement(row, 'ArgumentValueCollection')
    for index, value in enumerate(args): ET.SubElement(values, 'ArgumentValue', ArgumentIndex=str(index)).text = value
    return row


def squad_files(squads, names):
    """Serialize selected squads and every preview parent they require."""
    from mantini_core.mantini_pose import preview_reference
    definitions = {s.name: s for s in squads}
    pending = set(names) - {'', 'User Squad'}
    files = {}
    while pending:
        name = min(pending); pending.remove(name)
        key = 'squads/' + filename(name)
        if key in files: continue
        if name not in definitions: raise ValueError('Configure squad: ' + name)
        squad = definitions[name]
        files[key] = squad_xml(squad)
        parent = preview_reference(squad)
        if parent and parent != 'User Squad': pending.add(parent)
    return files


def reference_squads(path, rows):
    """Load reference-only parents when opening a standalone XML library."""
    from mantini_core.mantini_pose import preview_reference
    from mantini_core.mantini_library import read
    pending = {preview_reference(row) for row in rows} - {'', 'User Squad'}
    seen = {row.name for row in rows if isinstance(row, Squad)}
    result = []
    while pending - seen:
        name = min(pending - seen)
        if len(seen) >= 128: raise ValueError('Too many reference squads')
        try:
            definitions = read(find_resource(path, 'SQUADS', name), 'SQUADS')
        except ValueError as exc:
            if name not in USER_SQUAD_COPIES or str(exc) != f'Missing squads library: {name}': raise
            definitions = (Squad(name, inherit_user=True),)
        if len(definitions) != 1 or definitions[0].name != name: raise ValueError('Reference squad name changed: ' + name)
        squad = definitions[0]
        result.append(squad); seen.add(name)
        pending.add(preview_reference(squad))
        pending.difference_update(('', 'User Squad'))
    return tuple(result)


def bundle(item, graph_resolver=None):
    """Prepare all files before touching disk; include referenced resources only."""
    item.validate()
    root = ET.Element('TaskSet', Name=item.name, LoopIndex=str(item.loop_start))
    collection = ET.SubElement(root, 'TaskCollection')
    for index, task in enumerate(item.tasks):
        try: collection.append(native_task(task, graph_resolver))
        except ValueError as exc: raise ValueError(f'Task {index + 1}: {exc}') from exc
    files = {}
    wanted_points = {ref for t in item.tasks if t.kind in POINT_TASKS for ref in (t.point, t.facing) if ref}
    groups = {_point(ref)[0] for ref in wanted_points}
    available = {p.name for p in item.points}
    if wanted_points - available: raise ValueError('Import or configure points: ' + ', '.join(sorted(wanted_points - available)))
    for name in sorted(groups):
        files['point_sets/' + filename(name)] = point_xml(name, tuple(p for p in item.points if p.name.startswith(name + '/')))
    # Whole point sets are exported, including unused points and their parents.
    exported_points = tuple(p for p in item.points if p.name.partition('/')[0] in groups)
    files.update(squad_files(item.squads, referenced_squads(item, exported_points)))
    extra = asdict(item)
    # Resource files remain authoritative when Bonobo edits them separately.
    for key in ('points', 'squads', 'source', 'legacy_squads', 'legacy_map_xml'): extra.pop(key, None)
    files['task_sets/' + filename(item.name)] = xml_bytes(root, extra)
    return files


def restore_task_metadata(root, item):
    extra = extension(root)
    if extra is None: return item
    try:
        allowed = set(asdict(item)) - {'points', 'squads', 'source', 'legacy_squads', 'legacy_map_xml'}
        if extra.keys() - allowed: raise ValueError('Unknown Foundry XML metadata')
        extra = dict(extra)
        extra['tasks'] = tuple(Task(**row) for row in extra['tasks'])
        for key in ('character_filter', 'import_notes'):
            if key in extra: extra[key] = tuple(extra[key])
        extra['import_notes'] = tuple(dict.fromkeys((*item.import_notes, *extra.get('import_notes', ()))))
        result = replace(item, **extra)
        result.validate()
        return result
    except (TypeError, KeyError) as exc: raise ValueError('Invalid Foundry XML metadata') from exc


def transfer(project, entry, destination):
    """Copy dependencies, move only the primary file; preserve its original XML."""
    available, _ = catalog(project, entry.kind)
    if entry not in available: raise ValueError('Library changed; refresh the list')
    if (entry.scope, destination) not in {('PERSONAL', 'SHARED'), ('SHARED', 'PERSONAL')}:
        raise ValueError('Publish personal files or unpublish shared files')
    data = read_bytes(entry.path)
    root = xml_root(data)
    files = {KINDS[entry.kind][0] + '/' + filename(entry.name): data}
    if entry.kind == 'TASKS':
        # The project task catalog supplies argument *types* only. Script strings
        # are never evaluated, expanded or submitted to the game.
        definitions = {}
        for base in resource_roots(entry.path):
            types = base / 'tasktypes.xml'
            if types.is_file():
                for row in xml_root(read_bytes(types)).findall('TaskType'):
                    definitions.setdefault(row.get('ID'), row)
        for row in root.findall('./TaskCollection/Task'):
            definition = definitions.get(row.get('TaskTypeID'))
            if definition is None:
                from mantini_core.mantini_legacy import _bonobo
                converted = _bonobo(row)
                if any(t.kind == 'UNSUPPORTED' for t in converted):
                    raise ValueError(f"Missing tasktypes.xml definition for {row.get('TaskTypeID')}; cannot resolve dependencies")
                dependencies = {('SQUADS', name) for t in converted for name in squad_references(t) if name and name != 'User Squad'}
                dependencies |= {('POINTS', _point(ref)[0]) for t in converted if t.kind in POINT_TASKS for ref in (t.point, t.facing) if ref}
                for resource, name in dependencies:
                    files[KINDS[resource][0] + '/' + filename(name)] = dependency_bytes(entry.path, resource, name)
                continue
            args = {a.get('ArgumentIndex'): a.text or '' for a in row.findall('./ArgumentValueCollection/ArgumentValue')}
            for argument in definition.findall('./ArgumentCollection/Argument'):
                kind = argument.get('Type', '')
                resource = 'POINTS' if kind == 'PointSet' else 'SQUADS' if kind in {'SquadName', 'Squad', 'NonVehicleSquad', 'VehicleSquad', 'SquadStartingLocation'} else None
                if resource is None: continue
                name = args.get(argument.get('Index'), '')
                if kind == 'SquadStartingLocation': name = name.split('/')[0]
                if not name or name == 'User Squad': continue
                files[KINDS[resource][0] + '/' + filename(name)] = dependency_bytes(entry.path, resource, name)
            # Manual point arguments have no PointSet argument in the catalog.
            if row.get('TaskTypeID') == 'moveToPointManual':
                name = _point(args.get('1', ''))[0]
                files['point_sets/' + filename(name)] = read_bytes(find_resource(entry.path, 'POINTS', name))
    # Include reference-only parents transitively, also for point/squad exports.
    scanned = set()
    while set(files) - scanned:
        relative = next(iter(set(files)-scanned)); scanned.add(relative)
        metadata = extension(xml_root(files[relative])) or {}
        frames = metadata.get('point_frames', {}).values() if relative.startswith('point_sets/') else (metadata,)
        for frame in frames:
            if frame.get('space') not in {'ACTOR', 'VEHICLE'}: continue
            name = frame.get('object_name', '')
            if not name or name == 'User Squad': continue
            key = 'squads/' + filename(name)
            if key not in files:
                if len(files) >= 257: raise ValueError('Too many reference dependencies')
                files[key] = dependency_bytes(entry.path, 'SQUADS', name)
    target = dict(roots(project))[destination]
    return target, files


def write_files(base, files, *, overwrite=False, remove=None, expected=None):
    """Stage a bounded bundle, back up originals, then commit with rollback.

    A move never removes dependencies from their original scope. Read-only
    source-control files stay read-only and must be checked out by the user.
    """
    base = checked(base)
    if not files or len(files) > 257: raise ValueError('Invalid library bundle')
    paths, originals = {}, {}
    for relative, data in files.items():
        relative_path = Path(relative)
        if relative_path.is_absolute() or '..' in relative_path.parts or len(relative_path.parts) != 2 or relative_path.parts[0] not in {v[0] for v in KINDS.values()}:
            raise ValueError('Invalid library destination')
        filename(relative_path.stem)
        if relative_path.suffix.lower() != '.xml' or len(data) > MAX_FILE_BYTES: raise ValueError('Invalid XML output')
        target = checked(base / relative_path)
        if target in paths.values(): raise ValueError('Duplicate library destination')
        paths[relative] = target
        originals[target] = read_bytes(target) if target.exists() else None
        if originals[target] is not None and originals[target] != data and not overwrite:
            raise ValueError(f'{relative} already exists; enable Replace Matching Files to replace it')
    source = checked(remove) if remove else None
    source_data = read_bytes(source) if source else None
    if source and source in paths.values(): raise ValueError('Source and destination are the same')
    if source and expected != source_data: raise ValueError('Source changed; refresh and try again')
    # Check writability before the first mutation (Windows read-only attribute).
    import stat
    modifying = [(p, originals[p]) for rel, p in paths.items() if originals[p] != files[rel]]
    if source: modifying.append((source, source_data))
    for path, old in modifying:
        if old is not None and not path.stat().st_mode & stat.S_IWRITE: raise ValueError(f'Check out or make writable first: {path}')
    token = uuid.uuid4().hex
    backup = checked(base / 'foundry/backups' / token)
    staged, changed = {}, []
    try:
        if any(old is not None for _, old in modifying):
            backup.mkdir(parents=True)
            manifest = {}
            for index, (path, old) in enumerate(modifying):
                if old is None: continue
                name = f'{index:03d}_{path.name}'
                (backup / name).write_bytes(old)
                manifest[name] = str(path)
            (backup / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
        for rel, target in paths.items():
            if originals[target] == files[rel]: continue
            target.parent.mkdir(parents=True, exist_ok=True)
            checked(target)
            tmp = target.with_name(f'.mantini_{token}_{len(staged)}.tmp')
            staged[target] = tmp
            tmp.write_bytes(files[rel])
        for target, tmp in staged.items():
            if (read_bytes(target) if target.exists() else None) != originals[target]: raise ValueError('Destination changed; try again')
            tmp.replace(target)
            changed.append(target)
        if source:
            if read_bytes(source) != source_data: raise ValueError('Source changed; try again')
            source.unlink()
    except Exception:
        for target in reversed(changed):
            old = originals[target]
            if old is None: target.unlink(missing_ok=True)
            else:
                tmp = target.with_name('.mantini_rollback_' + token + '.tmp')
                tmp.write_bytes(old)
                tmp.replace(target)
        raise
    finally:
        for tmp in staged.values(): tmp.unlink(missing_ok=True)
    return backup if backup.exists() else None
