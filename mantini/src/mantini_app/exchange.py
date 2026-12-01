"""Desktop library operations. Preparation never writes files or runs scripts."""
from dataclasses import replace
from pathlib import Path

from mantini_core import mantini_exchange as xml, mantini_library, mantini_settings, mantini_spatial
from mantini_core import remote_mantini
from mantini_core.mantini_pose import preview_reference


def editor_files(project, item, setup, kind='TASKS', selected=''):
    if kind == 'TASKS':
        graphs = {}
        def graph(task):
            squad = next((s for s in item.squads if s.name == task.target), None)
            character = setup.get('character', '') if task.target == 'User Squad' or squad and squad.inherit_user else squad.character if squad else ''
            if not project or not character:
                raise ValueError('Choose the animation’s character and project, or set its graph in the task fields.')
            if character not in graphs:
                graphs[character] = remote_mantini.read_character(project.tags_root, character, game=project.game).graph
            return graphs[character]
        return xml.bundle(item, graph)
    if kind == 'SQUADS':
        if not selected:
            raise ValueError('Select a squad to export.')
        return xml.squad_files(item.squads, {selected})
    if kind != 'POINTS' or not selected:
        raise ValueError('Select a point to export its whole point set.')
    name = selected.partition('/')[0]
    points = tuple(p for p in item.points if p.name.startswith(name + '/'))
    files = xml.squad_files(item.squads, {preview_reference(p) for p in points})
    files['point_sets/' + xml.filename(name)] = xml.point_xml(name, points)
    return files


def entry_for_path(project, path, kind='TASKS'):
    if not project or not path:
        return None
    path = Path(path).absolute()
    entries, _ = xml.catalog(project.root, kind)
    return next((entry for entry in entries if entry.path == path), None)


def scope_for_path(project, path):
    if not project:
        return 'External'
    path = Path(path).absolute()
    for scope, base in xml.roots(project.root):
        if path.is_relative_to(base):
            return scope.title() if scope in {'PERSONAL', 'SHARED'} else scope
    return 'External'


def prepare_transfer(project, entry, destination):
    expected = xml.read_bytes(entry.path)
    base, files = xml.transfer(project.root, entry, destination)
    primary = xml.KINDS[entry.kind][0] + '/' + xml.filename(entry.name)
    if files[primary] != expected:
        raise ValueError('Source changed; refresh and try again.')
    return base, files, expected


def import_definitions(item, path, kind, *, overwrite=False):
    rows = mantini_library.read(path, kind)
    parents = xml.reference_squads(path, rows) if Path(path).suffix.lower() == '.xml' else ()
    changes = {}
    for key, incoming in (('points', rows if kind == 'POINTS' else ()),
                          ('squads', (*rows, *parents) if kind == 'SQUADS' else parents)):
        current = {r.name: r for r in getattr(item, key)}
        for row in incoming:
            if row.name in current and current[row.name] != row and not overwrite:
                raise ValueError(f'{row.name} already exists; enable Replace Matching Definitions to replace it.')
            current[row.name] = row
        changes[key] = tuple(current.values())
    result = replace(item, **changes)
    # Definitions can be imported while the task list is still being authored.
    # Validate their limits without requiring an already playable task set.
    for key, library_kind in (('points', 'POINTS'), ('squads', 'SQUADS')):
        if getattr(result, key):
            mantini_library.validate(getattr(result, key), library_kind)
    return result


def prepare_settings(project, settings, *, selections=True, view=False):
    values = mantini_settings.selections_for_project(settings, project.root, tags_root=project.tags_root) if selections else {}
    scenario = mantini_spatial.scenario_key(settings.scenario) if view else ''
    return values, scenario
