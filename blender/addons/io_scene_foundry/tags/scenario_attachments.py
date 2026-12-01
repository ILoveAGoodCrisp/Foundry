"""Scenario attachment ordering and restrictions shared by saving and live sync."""

PARENT = ('object data', 'parent id')


def order(model, selected):
    named = {}
    for key, point in model.items():
        if point.unique_name: named.setdefault(point.name, []).append(key)
    result, visiting, done = [], set(), set()
    def visit(key):
        if key in done: return
        if key in visiting: raise ValueError('Scenario object parents cannot form a cycle')
        visiting.add(key)
        point = model[key]
        if point.parent_name:
            parents = named.get(point.parent_name, [])
            if len(parents) != 1: raise ValueError(f'{point.name}: choose a unique named scenario parent')
            visit(parents[0])
        visiting.remove(key); done.add(key)
        if key in selected: result.append(key)
    for key in sorted(selected & model.keys()): visit(key)
    return result


def descendants(old, new, changed):
    changed = set(changed)
    while True:
        count = len(changed)
        names = {p.name for model in (old, new) for k, p in model.items() if k in changed and p.unique_name}
        changed.update(k for model in (old, new) for k, p in model.items() if p.parent_name and p.parent_name in names)
        if len(changed) == count: return changed


def validate(old, new, selected, document=None):
    order(new, selected)
    if document is not None:
        from .scenario_attachment_markers import Catalog
        catalog = getattr(document, '_attachment_catalog', None) or Catalog(document)
        named = {p.name: p for p in new.values() if p.unique_name}
    for key in selected & new.keys():
        point, previous = new[key], old.get(key)
        if not point.parent_name: continue
        if document is not None: catalog.validate(point, named.get(point.parent_name))
        # The preview is derived from the two marker choices. Reach ignores
        # authored child offsets, so new attached poses stay canonical.
        pose = (*point.position, *point.rotation, point.scale)
        old_pose = (*previous.position, *previous.rotation, previous.scale) if previous else ()
        if any(abs(a-b) > 1e-4 for a,b in zip(pose, (0.,0.,0.,0.,0.,0.,1.))):
            if previous is None or not previous.parent_name or any(abs(a-b) > 1e-4 for a,b in zip(pose, old_pose)):
                raise ValueError(f'{point.name}: attached children snap to their attachment point; detach before moving them')
