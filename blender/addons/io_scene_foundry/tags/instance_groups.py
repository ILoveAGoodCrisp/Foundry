"""Resolve H3/ODST model instance groups without retaining compiled masks."""
from dataclasses import dataclass
import math
import random


@dataclass(frozen=True)
class InstanceGroupMember:
    subgroup: int
    instances: str
    probability: float


@dataclass(frozen=True)
class InstanceGroup:
    choose_all: bool
    members: tuple[InstanceGroupMember, ...]


def select_instance_names(names, groups, group_index, *, all_choices=False, choose=None):
    """Choose authored names; None means no model-group restriction.

    All States retains the possible member choices for editing, as with model
    region permutations. A single state samples each weighted group once.
    """
    if group_index == -1:
        return None
    names = tuple(names)
    choose = random.choices if choose is None else choose

    def visit(index, ancestors):
        if index == -1 or index in ancestors:
            # Native preparation removes recursive subgroup edges.
            return set()
        if not 0 <= index < len(groups):
            raise ValueError(f'Model instance group index {index} is out of range')
        group = groups[index]
        members = group.members
        if members and not group.choose_all and not all_choices:
            weights = [m.probability if math.isfinite(m.probability) and m.probability > 0 else 0.
                       for m in members]
            if not any(weights):
                raise ValueError(f'Model instance group {index} has no positive choice weights')
            members = choose(members, weights=weights, k=1)
        selected = set()
        for member in members:
            if member.instances:
                # Native preparation uses a case-sensitive substring match.
                selected.update(name for name in names if member.instances in name)
            selected.update(visit(member.subgroup, ancestors | {index}))
        return selected

    return visit(group_index, set())
