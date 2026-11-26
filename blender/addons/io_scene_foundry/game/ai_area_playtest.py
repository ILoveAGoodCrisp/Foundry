"""Run and sample one Reach squad on the selected objective task."""
from dataclasses import dataclass
from math import dist
import time

from .reach_model import quote
from ..mantini import mantini_spatial_native as spatial
from ..tags.scenario_floor_points import inside


@dataclass(frozen=True)
class Target:
    squad: str
    objective: str
    task: str
    outline: tuple
    firing_points: tuple
    heights: tuple

    def contains(self, position):
        if self.outline:
            return self.heights[0] <= position[2] <= self.heights[1] and inside(*position[:2], self.outline)
        return any(dist(position, point) <= .75 for point in self.firing_points)


@dataclass(frozen=True)
class Sample:
    living: int
    observed_on_task: int
    reached: bool


def binding(session):
    info = session.info()
    if info.state != 'connected':
        raise ConnectionError('Live View disconnected during the playtest.')
    return info.connections, session.process.model_context()


def submit_place(session, expected, target):
    expression = f'(ai_place {quote(target)})'

    def run(client, deadline):
        if binding(session) != expected:
            raise ConnectionError('The game map changed before placing AI.')
        return client.request(expression, deadline - time.monotonic())

    return session._submit_operation(run, 8)


def submit(session, expected, target, *, start=False, step=0):
    squad = quote(target.squad)
    task_ref = quote(f'{target.objective}/{target.task}')

    def run(client, deadline):
        def check():
            if binding(session) != expected:
                raise ConnectionError('The Live View map changed during the playtest.')

        def request(expression):
            return client.request(expression, deadline - time.monotonic())

        def count(expression):
            result = request(expression)
            if result.type_id != 7 or result.value < 0:
                raise RuntimeError('Reach could not resolve the selected squad or task.')
            return result.value

        def actors(reference, total, limit):
            indices = range(min(total, limit))
            if total > limit:
                indices = ((step * limit + i) % total for i in indices)
            return {result.raw_value for index in indices
                    if (result := request(f'(list_get (ai_actors {reference}) {index})')).type_id == 71
                    and result.raw_value != 0xffffffff}

        check()
        living = count(f'(ai_living_count {squad})')
        if start:
            if request('(ai_enabled)').value is not True:
                raise ValueError('Enable AI in Halo Bridge to playtest the area.')
            if not living:
                check()
                request(f'(ai_place {squad})')
                living = count(f'(ai_living_count {squad})')
                if not living:
                    raise ValueError(f'{target.squad} did not spawn. Check its starting points and the active zone set.')
            check()
            if request(f'(ai_set_task {squad} {quote(target.objective)} {quote(target.task)})').value is not True:
                raise ValueError('Reach could not assign the selected objective task.')
        if not living:
            return Sample(0, 0, False)
        task_members = count(f'(list_count (ai_actors {task_ref}))')
        observed = set()
        if task_members:
            squad_members = count(f'(list_count (ai_actors {squad}))')
            observed = actors(squad, squad_members, 6) & actors(task_ref, task_members, 12)
        reached = False
        for handle in observed:
            try:
                if getattr(session.process, 'sapien_sync_version', 0) >= 4:
                    from .sapien_navigation import object_position
                    position = object_position(session, handle, deadline)
                else:
                    position, _, _ = spatial.object_pose(session, client, deadline, handle)
            except RuntimeError:
                # A unit may disappear between the object-list read and its pose.
                check()
                continue
            if target.contains(position):
                reached = True
                break
        check()
        return Sample(living, len(observed), reached)

    return session._submit_operation(run, 8)
