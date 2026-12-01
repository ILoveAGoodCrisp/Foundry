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
        raise ValueError(f'Animation alias must identify a graph state: {name!r}')
    return key, path


def build_rules(names, renames, copies, graph_path):
    """Resolve aliases/copies to actual source clips; any is a literal label."""
    networks = {animation_name_key(name): name for name in names}
    paths = {}
    rules = {}
    warnings = []
    for key, name in networks.items():
        path = graph_path(name)
        if path is not None:
            paths[path] = name

    def add(destination, source):
        original_key = animation_name_key(destination)
        if not original_key or any(c in destination for c in '=;\r\n'):
            raise ValueError(f'Invalid animation alias: {destination!r}')
        key, path = alias_destination(destination, graph_path)
        previous = paths.get(path) or networks.get(original_key) or networks.get(key)
        if previous is not None and animation_name_key(previous) != animation_name_key(source):
            raise ValueError(f'Animation alias {destination!r} conflicts with {previous!r}')
        networks[original_key] = source
        networks[key] = source
        paths[path] = source
        if key != animation_name_key(source):
            rules[key] = source

    for source, destination in renames:
        actual = networks.get(animation_name_key(source))
        if actual is None:
            warnings.append(f'Animation alias {destination!r}: source {source!r} is not exported')
            continue
        add(destination, actual)
    for source, destination in copies:
        src = tuple(animation_name_key(source).split(':'))
        dst = tuple(animation_name_key(destination).split(':'))
        if len(src) != 3 or len(dst) != 3 or not all(src + dst):
            raise ValueError('Legacy animation copies require mode, weapon class and weapon type; '
                             f'only Reach+ has Sets: {source!r} -> {destination!r}')
        if src == dst:
            continue
        members = [(path[3:], name) for path, name in paths.items() if path[:3] == src]
        if not members:
            warnings.append(f'Animation copy {source!r} -> {destination!r}: no exported source states')
        for tail, name in members:
            add(':'.join(dst + tail), name)
    return rules, warnings


def merge_rules(text, rules, available, selected, *, active=False, graph_path):
    """Replace owned rules, preserve manual text and inactive clip ownership."""
    if text.count(BEGIN) != text.count(END) or text.count(BEGIN) > 1:
        raise ValueError('rename.txt contains an incomplete Foundry alias section')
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
    owned = ({dst: src for dst, src in previous.items()
              if animation_name_key(src) in available and animation_name_key(src) not in selected}
             if active else {})
    for dst, src in rules.items():
        if animation_name_key(src) not in selected:
            continue
        if dst in owned and animation_name_key(owned[dst]) != animation_name_key(src):
            raise ValueError(f'Animation alias {dst!r} belongs to an inactive clip')
        owned[dst] = src
    destinations = {}
    for group in (manual, owned):
        for dst, src in group.items():
            _, path = alias_destination(dst, graph_path)
            previous_source = destinations.get(path)
            if previous_source is not None and animation_name_key(previous_source) != animation_name_key(src):
                raise ValueError(f'Conflicting manual/Blender animation aliases for {dst!r}')
            destinations[path] = src
    lines = [dst.replace(':', ' ') + ' = ' + src.replace(':', ' ')
             for dst, src in sorted(owned.items()) if dst not in manual]
    section = BEGIN + '\n' + '\n'.join(lines) + ('\n' if lines else '') + END
    return before.rstrip('\r\n') + ('\n' if before else '') + section + after.rstrip('\r\n') + '\n'
