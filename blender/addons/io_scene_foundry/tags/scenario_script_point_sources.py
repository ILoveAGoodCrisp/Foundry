"""Rewrite typed point-reference operands; leave comments and unrelated strings alone.

The fixed argument positions below are from Reach's supplied hs_doc.txt. Unknown
contexts containing affected names are rejected rather than rewritten by guesswork.
"""
from hashlib import sha256
from pathlib import Path

from .scenario_ai import block, value

POSITIONS = {'effect_new_random': {2: (1,), 4: (1,)},
 'effect_new_at_ai_point': {2: (1,)},
 'effect_new_at_point_set_point': {3: (1,)},
 'object_teleport_to_ai_point': {2: (1,)},
 'objects_distance_to_point': {2: (1,)},
 'ai_random_smart_point': {4: (0,)},
 'ai_nearest_point': {2: (1,)},
 'ai_get_point_count': {1: (0,)},
 'ai_point_set_get_point': {2: (0,)},
 'ai_teleport': {2: (1,)},
 'flock_destination_set_position': {3: (2,)},
 'mantini_add_starting_location_to_squad': {4: (3,)},
 'ai_play_line_on_point_set': {3: (1,), 4: (1,)},
 'cs_fly_to': {1: (0,), 3: (2,), 2: (0,), 4: (2,)},
 'cs_fly_to_and_face': {2: (0, 1), 4: (2, 3), 3: (0, 1), 5: (2, 3)},
 'cs_fly_by': {1: (0,), 3: (2,), 2: (0,), 4: (2,)},
 'cs_go_to': {1: (0,), 3: (2,), 2: (0,), 4: (2,)},
 'cs_go_by': {2: (0, 1), 4: (2, 3), 3: (0, 1), 5: (2, 3)},
 'cs_go_to_and_face': {2: (0, 1), 4: (2, 3)},
 'cs_go_to_and_posture': {2: (0,), 4: (2,)},
 'cs_go_to_nearest': {1: (0,), 3: (2,)},
 'cs_move_towards_point': {2: (0,), 4: (2,)},
 'cs_swarm_to': {2: (0,), 4: (2,)},
 'cs_swarm_from': {2: (0,), 4: (2,)},
 'cs_grenade': {2: (0,), 4: (2,)},
 'cs_action': {2: (0,), 4: (2,)},
 'cs_custom_animation': {4: (3,), 6: (5,)},
 'cs_custom_animation_death': {4: (3,), 6: (5,)},
 'cs_custom_animation_loop': {4: (3,), 5: (4,)},
 'cs_deploy_turret': {1: (0,), 3: (2,)},
 'cs_look': {2: (1,), 3: (2,)},
 'cs_aim': {2: (1,), 3: (2,)},
 'cs_face': {2: (1,), 3: (2,)},
 'cs_shoot_point': {2: (1,), 3: (2,)},
 'cs_teleport': {2: (0, 1), 3: (1, 2)},
 'player_control_lock_gaze': {3: (1,)}}
def tokens(data):
    i, size = 0, len(data)
    while i < size:
        start = i
        if data[i] in b' \t\r\n\x00':
            i += 1; continue
        if data[i:i+2] == b';*':
            depth = 1; i += 2
            while i < size and depth:
                pair = data[i:i+2]
                if pair == b';*': depth += 1; i += 2
                elif pair == b'*;': depth -= 1; i += 2
                else: i += 1
            if depth: raise ValueError('Unclosed HaloScript comment; fix the source before renaming script points.')
            continue
        if data[i:i+1] == b';':
            while i < size and data[i] not in b'\r\n': i += 1
            continue
        if data[i:i+1] == b'"':
            i += 1
            while i < size and data[i:i+1] != b'"':
                i += 2 if data[i:i+1] == b'\\' else 1
            if i >= size: raise ValueError('Unclosed HaloScript string; fix the source before renaming script points.')
            i += 1
        elif data[i] in b'()': i += 1
        else:
            while i < size and data[i] not in b' \t\r\n\x00();"': i += 1
        yield data[start:i], start, i


def parse(data):
    root, stack = [], []
    current = root
    for token, start, end in tokens(data):
        if token == b'(':
            child = []; current.append(child); stack.append(current); current = child
        elif token == b')':
            if not stack: raise ValueError('Unbalanced HaloScript source; fix the source before editing referenced points.')
            current = stack.pop()
        else: current.append((token, start, end))
    if stack: raise ValueError('Unbalanced HaloScript source; fix the source before editing referenced points.')
    return root


def text(atom):
    return atom[0].strip(b'"').decode('ascii', errors='replace').casefold() if isinstance(atom, tuple) else ''


def declarations(trees):
    functions, variables = {}, {}
    for tree in trees:
        for node in tree:
            if not isinstance(node, list) or not node: continue
            if text(node[0]) == 'global' and len(node) >= 4:
                variables[text(node[2])] = text(node[1])
            if text(node[0]) == 'script' and len(node) >= 4 and text(node[1]) in ('static', 'stub'):
                name = node[3]
                if isinstance(name, list) and name:
                    parameters = name[1:]
                    functions[text(name[0])] = (text(node[2]), tuple(text(p[0]) if isinstance(p,list) and p else '' for p in parameters))
                else: functions[text(name)] = (text(node[2]), ())
    return functions, variables


def rewrite(data, changes, functions=None, variables=None, *, reference_type='point_reference', positions=None,
            reject_unverified=False):
    from .scenario_mission_signatures import POSITIONS as mission_positions
    from .scenario_players import POSITIONS as profile_positions
    from .scenario_trigger_behaviour import POSITIONS as trigger_positions
    from .scenario_zone_sets import POSITIONS as zone_positions
    from .scenario_designer_zones import POSITIONS as designer_positions
    from .scenario_interpolators import POSITIONS as interpolator_positions
    from .scenario_sound_effects import POSITIONS as sound_effect_positions
    # Equal names in different reference namespaces are legal. Recognize the
    # other namespaces' functions too, without rewriting their operands.
    known = {'point_reference': POSITIONS, **mission_positions, 'starting_profile': profile_positions,
             'trigger_volume': trigger_positions, 'zone_set': zone_positions, 'designer_zone': designer_positions,
             'scenario_interpolator': interpolator_positions, 'sound_effect': sound_effect_positions}
    typed = positions if positions is not None else known[reference_type]
    positions = {fn: {argc: () for argc in variants} for table in known.values() for fn, variants in table.items()}
    for fn, variants in typed.items():positions.setdefault(fn, {}).update(variants)
    tree = parse(data)
    local_functions, local_variables = declarations([tree])
    functions = dict(functions or {}, **local_functions); variables = dict(variables or {}, **local_variables)
    edits = []
    def visit(node, expected='', scope=None):
        scope = scope or variables
        if isinstance(node, tuple):
            name = text(node)
            if name not in changes or (name in scope and not node[0].startswith(b'"')): return
            target = changes[name]
            if expected == reference_type:
                if target is None: raise ValueError(f'Script source still references {name}. Update and compile that script before deleting it.')
                token, start, end = node
                replacement = target.encode('ascii')
                if token.startswith(b'"') or any(c in replacement for c in b' \t\r\n'):
                    replacement = b'"'+replacement+b'"'
                edits.append((start,end,replacement))
            elif reference_type == 'trigger_volume' and expected == 'string_id':
                raise ValueError(f'{name} is used as a script string ID. Update that reference and compile scripts separately before renaming this trigger.')
            elif not expected or reject_unverified and expected != 'string':
                raise ValueError(f'Cannot verify the script reference {name}. Update its source and compile separately before changing it.')
            return
        if not node: return
        fn = text(node[0]); args = node[1:]
        if fn == 'global' and len(args) >= 3:
            visit(args[2], text(args[0]), scope); return
        if fn == 'script':
            typed = len(args)>2 and text(args[0]) in ('static','stub')
            result = text(args[1]) if typed else 'void'
            name = args[2] if typed else args[1] if len(args)>1 else None
            local = dict(scope)
            if isinstance(name,list):
                for param in name[1:]:
                    if isinstance(param,list) and len(param)==2: local[text(param[1])] = text(param[0])
            for child in args[3 if typed else 2:]: visit(child,result,local)
            return
        if fn == 'set' and len(args)==2:
            visit(args[1],scope.get(text(args[0]),''),scope); return
        if fn == 'if':
            for i,child in enumerate(args): visit(child,'boolean' if i==0 else expected,scope)
            return
        if fn in ('begin','begin_random'):
            for child in args: visit(child,expected,scope)
            return
        if fn == 'cond':
            for branch in args:
                if isinstance(branch,list):
                    for i,child in enumerate(branch): visit(child,'boolean' if i==0 else expected,scope)
            return
        operands = positions.get(fn,{}).get(len(args))
        signature = functions.get(fn)
        for i,child in enumerate(args):
            kind = (reference_type if i in operands else 'other') if operands is not None else (
                signature[1][i] if signature and i<len(signature[1]) else 'string' if fn in ('print','log_print') else '')
            if reference_type == 'trigger_volume' and fn == 'zone_set_trigger_volume_enable' and i == 0:
                kind = 'string_id'
            visit(child,kind,scope)
    for node in tree: visit(node)
    result = data
    for start,end,replacement in sorted(edits,reverse=True): result = result[:start]+replacement+result[end:]
    return result


def changes(before, after, mapping):
    from .scenario_script_points import reference_target, remapped_reference
    result = {}
    for old,new in mapping.items():
        prior = reference_target(before.sets,old)
        current = reference_target(after.sets,new) if new is not None else None
        if prior != current:
            key = '/'.join(n for n in prior if n is not None)
            result[key.casefold()] = '/'.join(n for n in current if n is not None) if current else None
        if old & 0xffff == 0xffff and new is not None:
            try:
                remapped_reference(before.sets, mapping, old)
            except ValueError:
                # Also protect indexed uses in not-yet-compiled external scripts.
                result[prior[0].casefold()] = None
    return result


def stage(document, before, after, mapping):
    return stage_renames(document, changes(before,after,mapping))


def check_named_calls(document, old, new, *, positions, label, reference_type):
    """Keep names used as the first string-id argument of these commands."""
    removed = {name for name in old or () if not new[name] or (new[name] > 1 and new[name] != old[name])}
    if old is not None and not removed:
        return
    root = document.tag.root()
    rows = block(root, 'hs syntax datums')
    strings = value(root, 'script string data')

    def token(row):
        offset = value(row, 'source_offset')
        if 0 <= offset < len(strings):
            return strings[offset:offset + 256].split(b'\0', 1)[0].decode('ascii', errors='replace').strip('"').casefold()
        return ''

    for row in rows:
        # A function-name primitive (type 2) links to its first argument with a salted index.
        if value(row, 'type') != 2 or not value(row, 'flags') & 1 or token(row) not in positions:
            continue
        link = value(row, 'next node index') & 0xffffffff
        index = link & 0xffff
        if index < len(rows):
            arg = rows[index]
            if (value(arg, 'datum header') & 0xffff == link >> 16 and value(arg, 'type') == 11
                    and value(arg, 'flags') & 1 and not value(arg, 'flags') & 20):
                name = token(arg)
                if name:
                    if name in removed or (old is None and new[name] != 1):
                        raise ValueError(f'Compiled HaloScript still uses {label} "{name}". Keep that name unique or update and compile the script.')
                    continue
        raise ValueError(f'Compiled HaloScript chooses the {label} at runtime. Keep the existing names when editing this tag.')
    stage_renames(document, dict.fromkeys(removed), reference_type=reference_type,
                  positions=positions, validate_only=True)


def stage_renames(document, renames, *, reference_type='point_reference', positions=None, read_dependencies=None,
                  reject_unverified=False, validate_only=False):
    if not renames: return ()
    def rewrite_source(data): return rewrite(data,renames,functions,variables,reference_type=reference_type,positions=positions,
                                            reject_unverified=reject_unverified)
    rows = block(document.tag.root(),'source files')
    sources = [(value(row,'name'), row.field('source').value) for row in rows]
    functions,variables = declarations([parse(data) for _,data in sources])
    replacements = [rewrite_source(data) for _,data in sources]
    # Referenced external sources are saved in the same transaction as the tag.
    # Never follow a project junction into a different editing kit.
    data_root = document.tags_root.parent/'data'
    files = dict(getattr(document, '_scenario_source_updates', {}))
    names = {name.casefold() for name,_ in sources}
    local_scripts = data_root / document.system_path.relative_to(document.tags_root).parent / 'scripts'
    candidates = list(local_scripts.rglob('*.hsc')) if local_scripts.is_dir() else []
    globals_folder = data_root/'globals'
    if globals_folder.is_dir():
        candidates.extend(path for path in globals_folder.glob('*.hsc') if path.stem.casefold() in names)
    for path in candidates:
        from .scenario_save_history import read_bytes
        original = read_bytes(path)
        stamp = sha256(original).hexdigest()
        if read_dependencies is not None:
            read_dependencies.append((path, path.resolve(), stamp))
        if path in files and files[path][1] != stamp:
            raise ValueError(f'{path.name} changed on disk while preparing the scenario save. Save again to include the new source.')
        updated = rewrite_source(files[path][0] if path in files else original)
        if original == updated:
            files.pop(path, None)
            continue
        if path.parent == globals_folder:
            raise ValueError(f'{path.name} is shared by other scenarios. Update and compile its point references separately before changing these targets.')
        if not data_root.resolve().is_relative_to(document.tags_root.parent.resolve()) or not path.resolve().is_relative_to(data_root.resolve()):
            raise ValueError(f'{path.name} is linked outside this project. Update that script separately before renaming its point references.')
        files[path] = (updated,stamp)
    if not validate_only:
        for row,updated in zip(rows,replacements): row.field('source').set(updated)
        document._scenario_source_updates = files
    return tuple((path,data,stamp) for path,(data,stamp) in files.items())
