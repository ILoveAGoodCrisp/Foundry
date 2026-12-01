"""Clear retired objective links without replacing a running performance."""
from collections import Counter
import struct

from .sapien_authoring import root_layout


UNASSIGNED = struct.pack('<hh', -1, -1)


def expected_targets(owner, desired, preview):
    if preview is None:
        return {}
    writer = getattr(owner.session, 'sapien_authoring_state', {}).get('performances')
    if writer is None:
        return {}
    rows = {row.name.casefold(): row.tree for row in preview.after}
    names = desired.names()
    objective_slots = {row['name']: i for i, row in enumerate(names) if row['name']}
    task_slots = [{label: j for j, label in enumerate(row['tasks']) if label} for row in names]
    expected = {}
    for name, slot in writer.slots.items():
        tree = rows.get(name)
        targets = next((children for offset, _, children in tree.children if offset == 84), ()) if tree else ()
        pairs = Counter()
        for row in targets:
            selectors = {kind: target for _, kind, target in row.selectors}
            oi = objective_slots.get(selectors.get('ai objectives'))
            if oi is not None:
                task = selectors.get('task')
                ti = task_slots[oi].get(task[1]) if task else -1
                if ti is not None:
                    pairs[struct.pack('<hh', oi, ti)] += 1
        expected[slot] = pairs
    return expected


def plan(owner, previous, desired, retired, preview=None):
    before, before_tasks = previous.maps()
    after, after_tasks = desired.maps()

    def active(objectives, tasks):
        return {native: {-1, *(slot for slot in tasks[logical].values() if slot >= 0)}
                for logical, native in objectives.items() if native >= 0}

    old, new = active(before, before_tasks), active(after, after_tasks)
    if old == new or not retired and all(tasks <= new.get(i, set()) for i, tasks in old.items()):
        return [], [], retired
    # Native objective/task slots remain stable. Only retirement or restoration
    # can change the meaning of an existing pair.
    offset, stride = root_layout()['thespian']
    rows, root_guards = owner.block(owner.root + offset, stride, 256)
    wanted = expected_targets(owner, desired, preview)
    writes, guards, remembered = [], list(root_guards), {}
    for slot, address in enumerate(rows):
        name = owner.process.read(address, 4)
        targets, more = owner.block(address + 84, 4, 8)
        guards.extend(more)
        guards.append((address, name))
        data = [owner.process.read(target, 4) for target in targets]
        remaining = wanted[slot] - Counter(data) if slot in wanted else None
        for index, (target, raw) in enumerate(zip(targets, data)):
            key = slot, index
            prior = retired.get(key)
            if raw == UNASSIGNED and prior and name == prior[0]:
                pair = prior[1]
                oi, ti = struct.unpack('<hh', pair)
                if ti in new.get(oi, ()):
                    if remaining is None or remaining[pair]:
                        writes.append((target, raw, pair))
                        if remaining is not None:
                            remaining[pair] -= 1
                else:
                    remembered[key] = prior
            else:
                oi, ti = struct.unpack('<hh', raw)
                if ti in old.get(oi, ()) and ti not in new.get(oi, ()):
                    writes.append((target, raw, UNASSIGNED))
                    remembered[key] = name, raw
    return writes, guards if writes else [], remembered
