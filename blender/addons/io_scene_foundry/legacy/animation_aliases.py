"""Native alias rules for pre-Reach graphs, with separately owned file content."""
from ..tags.animation_names import animation_name_key

BEGIN = '; BEGIN FOUNDRY ANIMATION ALIASES'
END = '; END FOUNDRY ANIMATION ALIASES'


def alias_destination(name, graph_path):
    """A bare alias names a root state; a bare source filename stays custom."""
    key = animation_name_key(name)
    path = graph_path(name)
    if path is None:
        # Imported graph paths omit their leading any labels. Restore that
        # context only for destinations, including e.g. airborne:var1.
        key = 'any:any:any:' + key
        path = graph_path(key)
    if path is None:
        raise ValueError(f'Animation rename {name!r} must identify a graph state')
    return key, path


def _imported_transition_destination(name):
    """Recover a pre-fix import that used the nested transition's full name."""
    parts = animation_name_key(name).split(':2:')
    if len(parts) != 3 or any(char in name for char in '=;\r\n'):
        return None
    source, nested, target = (part.split(':') for part in parts)
    if (len(source) == 5 and source[3] == 'any' and len(nested) <= 4
            and nested[-1] == source[4]
            and len(target) == 3 and target[0] == target[2]):
        return ':'.join((*source[:3], source[4], '2', *target[:2]))
    return None


def _imported_copy_prefix(tokens):
    # Older Halo 3 imports inserted Reach's default Set on both prefixes.
    return tokens[:3] if len(tokens) == 4 and tokens[3] == 'any' else tokens


def _compiler_slot(path):
    # Tool adds one state per variant chain. A rename points at a clip in it.
    if len(path) > 4 and path[-1].startswith('var'):
        return path[:-1]
    return path


def _clip_order(path, slot, name):
    if path == slot:
        return -1, name.casefold()
    variant = path[-1][3:]
    return (int(variant) if variant.isascii() and variant.isdigit() else float('inf'), name.casefold())


def build_rules(names, renames, copies, graph_path, *, repair_imported_aliases=False):
    """Resolve aliases/copies to actual source clips; any is a literal label."""
    networks = {animation_name_key(name): name for name in names}
    paths = {}
    rules = {}
    warnings = []
    imported_transitions = 0
    imported_copies = 0
    rename_entries = []
    for source, destination in renames:
        repaired = _imported_transition_destination(destination) if repair_imported_aliases else None
        imported_transitions += repaired is not None
        rename_entries.append((source, repaired or destination))
    copy_entries = []
    for source, destination in copies:
        src = tuple(animation_name_key(source).split(':'))
        dst = tuple(animation_name_key(destination).split(':'))
        fixed_src = _imported_copy_prefix(src) if repair_imported_aliases else src
        fixed_dst = _imported_copy_prefix(dst) if repair_imported_aliases else dst
        imported_copies += (fixed_src, fixed_dst) != (src, dst)
        copy_entries.append((source, destination, fixed_src, fixed_dst))
    if imported_transitions or imported_copies:
        warnings.append(f'Recovered legacy import data for {imported_transitions} transition '
                        f'renames and {imported_copies} hierarchy copies')

    priorities = {}
    for name in networks.values():
        try:
            path = graph_path(name)
        except ValueError as exc:
            warnings.append(f'{exc}. Keeping the clip without a graph state')
            continue
        if path is not None:
            slot = _compiler_slot(path)
            priority = _clip_order(path, slot, name)
            if slot not in priorities or priority < priorities[slot]:
                priorities[slot] = priority
                paths[slot] = name

    def add(destination, source):
        original_key = animation_name_key(destination)
        if not original_key or any(c in destination for c in '=;\r\n'):
            warnings.append(f'Skipped invalid animation rename {destination!r} from {source!r}')
            return
        try:
            key, path = alias_destination(destination, graph_path)
        except ValueError as exc:
            warnings.append(f'Skipped animation rename {destination!r} from {source!r}. {exc}')
            return
        if key == animation_name_key(source):
            return
        slot = _compiler_slot(path)
        existing_state = paths.get(slot)
        previous = existing_state or networks.get(original_key) or networks.get(key)
        if previous is not None and animation_name_key(previous) != animation_name_key(source):
            # Tool populates clips first and refuses to replace an occupied state.
            warnings.append(f'Skipped animation rename {destination!r} from {source!r}. Keeping {previous!r}')
            return
        networks[original_key] = source
        networks[key] = source
        paths[slot] = source
        if existing_state is None:
            rules[key] = source

    for source, destination in rename_entries:
        actual = networks.get(animation_name_key(source))
        if actual is None:
            warnings.append(f'Skipped animation rename {destination!r} because source {source!r} is missing from the export')
            continue
        add(destination, actual)
    for source, destination, src, dst in copy_entries:
        if len(src) != 3 or len(dst) != 3 or not all(src + dst):
            warnings.append(f'Skipped animation copy {source!r} -> {destination!r}. '
                            'Legacy copies require mode, weapon class and weapon type')
            continue
        if src == dst:
            continue
        members = [(path[3:], name) for path, name in paths.items() if path[:3] == src]
        if not members:
            warnings.append(f'Animation copy {source!r} -> {destination!r}: no exported source states')
        for tail, name in members:
            add(':'.join(dst + tail), name)
    return rules, warnings


def merge_rules(text, rules, available, selected, *, active=False, graph_path, warnings):
    """Replace owned rules, preserve manual text and inactive clip ownership."""
    if text.count(BEGIN) != text.count(END) or text.count(BEGIN) > 1:
        raise ValueError('rename.txt contains an incomplete Foundry animation rename section')
    before, after, managed = text, '', ''
    if BEGIN in text:
        before, remainder = text.split(BEGIN)
        managed, after = remainder.split(END)
    def parse(content):
        result = {}
        for line in content.splitlines():
            line = line.partition(';')[0].strip()
            if not line:
                continue
            if line.count('=') != 1:
                raise ValueError(f'Cannot read rename.txt rule: {line!r}')
            destination, source = (part.strip().strip('"') for part in line.split('='))
            key, _ = alias_destination(destination, graph_path)
            if key in result and animation_name_key(result[key]) != animation_name_key(source):
                raise ValueError(f'Conflicting rename.txt rules for {destination!r}')
            result[key] = source
        return result
    manual = parse(before + after)
    previous = parse(managed)
    available = {animation_name_key(name) for name in available}
    selected = {animation_name_key(name) for name in selected}
    destinations = {}
    for dst, src in manual.items():
        _, path = alias_destination(dst, graph_path)
        slot = _compiler_slot(path)
        previous_source = destinations.setdefault(slot, src)
        if animation_name_key(previous_source) != animation_name_key(src):
            raise ValueError(f'Conflicting manual animation renames for {dst!r}')
    # Reserve inactive slots before new rules, including alternate variant spellings.
    candidates = [(dst, src) for dst, src in previous.items() if active
                  and animation_name_key(src) in available and animation_name_key(src) not in selected]
    candidates.extend((dst, src) for dst, src in rules.items() if animation_name_key(src) in selected)
    owned = {}
    for dst, src in candidates:
        _, path = alias_destination(dst, graph_path)
        slot = _compiler_slot(path)
        if slot in destinations:
            if animation_name_key(destinations[slot]) != animation_name_key(src):
                warnings.append(f'Skipped animation rename {dst!r} from {src!r}. Keeping {destinations[slot]!r}')
            continue
        destinations[slot] = src
        owned[dst] = src
    lines = [dst.replace(':', ' ') + ' = ' + src.replace(':', ' ') for dst, src in sorted(owned.items())]
    section = BEGIN + '\n' + '\n'.join(lines) + ('\n' if lines else '') + END
    return before.rstrip('\r\n') + ('\n' if before else '') + section + after.rstrip('\r\n') + '\n'
