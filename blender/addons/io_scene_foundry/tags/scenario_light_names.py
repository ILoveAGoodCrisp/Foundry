"""Keep Reach light names in stable slots in the scenario object-name block."""
import re

from .scenario_ai import block, value


TABLE = 'object names'
DEFINITION = 'scenario_object_names_block'
LIMIT = 2048
EMPTY = ('', -1, -1)
SHAPE = re.compile(r'[A-Za-z_][A-Za-z_0-9]{0,126}\Z')
OBJECT_NAME_TYPES = {'object_name', 'unit_name', 'vehicle_name', 'weapon_name',
                     'device_name', 'scenery_name', 'effect_scenery_name'}


def read_names(root):
    return tuple((value(row, 'name') or '', value(row, 'object_type'), value(row, 'scenario_datum_index'))
                 for row in block(root, TABLE))


def validate_labels(before, after):
    old = {r.uid: r for r in before.rows}
    names = [row.label.casefold() for row in after.rows if row.label]
    if len(names) != len(set(names)):
        raise ValueError('Use a distinct scenario name for each light volume.')
    for row in after.rows:
        previous = old.get(row.uid)
        if row.label and (previous is None or previous.label != row.label) and not SHAPE.fullmatch(row.label):
            raise ValueError('Light names need 1–127 letters, digits or underscores and must start with a letter or underscore.')


def plan(before, after, names, slots):
    """Use a shared table snapshot and retain each light's reserved slot."""
    old = {row.uid: row for row in before.rows}
    desired = {row.uid: row for row in after.rows}
    result = list(names)
    updated = slots.copy()
    assigned = {}
    retired = {}
    renames = {}
    for uid, previous in old.items():
        row = desired.get(uid)
        if previous.label and (row is None or row.label != previous.label):
            index = slots[uid]
            if not 0 <= index < len(names) or names[index] != (previous.label, -1, -1):
                raise ValueError('The light name is shared or belongs to another scenario placement.')
            renames[previous.label.casefold()] = row.label if row and row.label else None
            if not row or not row.label:
                retired[index] = previous.label
                result[index] = EMPTY
    for row in after.rows:
        previous = old.get(row.uid)
        if not row.label:
            # Legacy unbound name slots may have no text. Retain such indices
            # on unchanged, surviving rows.
            assigned[row.uid] = previous.name if previous and not previous.label else -1
            continue
        slot = updated.get(row.uid)
        if slot is None:
            if len(result) == LIMIT:
                raise ValueError('All 2,048 scenario name slots are reserved.')
            slot = updated[row.uid] = len(result)
            result.append(EMPTY)
        if (not 0 <= slot < len(result)
                or not previous and result[slot] != EMPTY
                or previous and not previous.label and result[slot] != EMPTY):
            raise ValueError('The light name slot is already occupied.')
        if not previous or previous.label != row.label:
            result[slot] = (row.label, -1, -1)
        assigned[row.uid] = slot
    occupied = {}
    for index, (name, _, _) in enumerate(result):
        if name:
            occupied.setdefault(name.casefold(), []).append(index)
    for row in after.rows:
        if row.label and occupied.get(row.label.casefold()) != [assigned[row.uid]]:
            raise ValueError(f'{row.label}: this scenario name is already in use.')
    return tuple(result),updated,assigned,retired,renames


def scripted_name_types(schema):
    return {i for i, name in enumerate(schema['enums_flags']['hs_types_enum']['options'])
            if name.split('{')[0] in OBJECT_NAME_TYPES}


def guard_disk(document, retired, *, skip_root=frozenset({'light volumes'})):
    if not retired:
        return
    from .scenario_markers import scenario_schema
    from .scenario_object_edits import index_fields
    for field, _ in index_fields(document, {DEFINITION}, skip_root=skip_root):
        if field.value in retired:
            raise ValueError(f'{retired[field.value]} is referenced by another scenario entry.')
    types = scripted_name_types(scenario_schema('reach'))
    for row in block(document.tag.root(), 'hs syntax datums'):
        if value(row, 'datum header') and value(row, 'type') in types and value(row, 'flags') & 21 == 1:
            slot = value(row, 'data') & 0xffffffff
            if slot in retired:
                raise ValueError(f'Compiled scripts still reference {retired[slot]}.')


def write(document, current, desired):
    if current == desired:
        return
    rows = block(document.tag.root(), TABLE)
    for i, entry in enumerate(desired):
        if i >= len(current):
            row = rows[rows.add()]
        elif entry != current[i]:
            row = rows[i]
        else:
            continue
        for field, component in zip(('name', 'object_type', 'scenario_datum_index'), entry):
            row.field(field).set(component)
