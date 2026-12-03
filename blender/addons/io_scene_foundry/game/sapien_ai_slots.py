"""Session-only AI slots. File order and live runtime identities are separate.

Retired slots are never reused by another Blender identity. Undo restores the
same slot; saving still uses the ordinary compact scenario authoring model.
"""
from copy import deepcopy
import struct

from .sapien_objective_tree import PendingEdit


class Slots:
    LIMITS = {'groups': 130, 'squads': 256}

    def __init__(self, state):
        self.keys = {name: [row['key'] for row in state[name]] for name in self.LIMITS}

    def plan(self, state):
        result = deepcopy(self)
        for name, limit in self.LIMITS.items():
            for row in state[name]:
                if row['key'] not in result.keys[name]:result.keys[name].append(row['key'])
            if len(result.keys[name]) > limit:
                raise PendingEdit('This session has used all live AI slots; save and reload Live View')
        return result

    def index(self, name, key):
        return self.keys[name].index(key)

    def mapping(self, state):
        result = {g['key']: self.index('groups', g['key']) for g in state['groups']}
        for s in state['squads']:
            si = result[s['key']] = self.index('squads', s['key'])
            result.update({p['key']: (si, i) for i, p in enumerate(s['points'])})
            result.update({f['key']: (si, i) for i, f in enumerate(s.get('formations', ()))})
        return result

    def arrange(self, state, groups, squads, previous):
        """Build physical blocks, with inert definitions for retired slots."""
        result = {}
        for name, nodes in (('groups', groups), ('squads', squads)):
            active = {row['key']: node for row, node in zip(state[name], nodes)}
            physical = []
            for key in self.keys[name]:
                node = active.get(key)
                if node is None:
                    node = deepcopy(previous[name][key])
                    node.raw[:32] = bytes(32)
                    if name == 'groups':
                        struct.pack_into('<hh', node.raw, 32, -1, -1)
                    else:
                        struct.pack_into('<hhh', node.raw, 38, -1, -1, -1)
                        struct.pack_into('<h', node.raw, 44, -1)
                        node.children[('spawn points',)] = []
                        node.children[('spawn formations',)] = []
                        node.children[('designer', 'cells')] = []
                        node.children[('templated', 'cells')] = []
                physical.append(node)
            for row, node in zip(state[name], nodes):
                struct.pack_into('<h', node.raw, 32 if name == 'groups' else 38,
                                 self.index('groups', row['parent']) if row['parent'] else -1)
            result[name] = physical
        return result['groups'], result['squads']


def retired_squads(before, after, slots):
    """Only affected squads lose actors when their child indices change.

    A reordering of the outer list leaves every actor and squad datum alone.
    Erase happens against the old definitions, before a removed cell/start can
    become a different identity. Re-place is an explicit user action.
    """
    current = {s['key']: s for s in after['squads']}
    def children(s):return s['branch'], [c['key'] for c in s['cells']], [p['key'] for p in s['points']]
    def formations_shifted(old, new):
        # Appending a formation leaves every running actor's spawn selector valid.
        prior = [f['key'] for f in old.get('formations', ())]
        return prior != [f['key'] for f in new.get('formations', ())][:len(prior)]
    return [slots.index('squads', s['key']) for s in before['squads']
            if s['key'] not in current or children(s) != children(current[s['key']])
            or formations_shifted(s, current[s['key']])]
