"""Bounded, asynchronous Reach task inspection; never enables object tracking."""
import time
import struct
from dataclasses import dataclass

from .ai_area_playtest import binding
from .reach_model import quote


STATES = ('never', 'occupied', 'empty', 'inactive', 'exhausted')
MAX_TASKS = 4
MAX_ACTORS = 64


@dataclass(frozen=True)
class Locations:
    binding: tuple
    objects: tuple
    world_space: bool = True


def actor_handles(request, argument):
    """Read the actors belonging to one already-quoted HaloScript selection."""
    result = request(f'(list_count (ai_actors {argument}))')
    if result.type_id not in (7, 8) or type(result.value) is not int or result.value < 0:
        raise ValueError('Reach could not count actors for this selection.')
    count = result.value
    handles = set()
    for index in range(min(count, MAX_ACTORS)):
        result = request(f'(list_get (ai_actors {argument}) {index})')
        if result.type_id == 71 and result.raw_value != 0xffffffff:
            handles.add(result.raw_value)
    return handles, count


def world_locations(session, expected, handles, deadline):
    """Read selected actor world poses on the session worker."""
    from . import sapien_sync_native as native
    from .runtime_objects import Object
    from .dropped_object_sync import Pose
    handles=tuple(sorted(set(handles)))[:MAX_ACTORS]
    if binding(session)!=expected:raise ConnectionError('The game changed before locating actors.')
    native.require_ready(session.process)
    p=session.process;root=expected[1][2]
    at=p.sapien_sync_callback+native.CUE_DATA+0x2000
    results=native.exchange(session,expected,[(root+0x734,p.read(root+0x734,12))],[],deadline,
        operations=[(12,handle,at+i*64,1,0) for i,handle in enumerate(handles)]) if handles else []
    raw=p.read(at,len(handles)*64) if handles else b'';objects=[]
    for i,(handle,valid) in enumerate(zip(handles,results)):
        if not valid:continue
        values=struct.unpack_from('<14fII',raw,i*64)
        if values[14]!=handle:raise ValueError('Actor handle changed while locating task actors.')
        pose=Pose(values[10:13],values[1:4],values[7:10],values[0]*values[13])
        pose.validate()
        objects.append(Object(handle,0xffffffff,values[15],'CHARACTER','Task actor',pose,bytes(8)))
    if binding(session)!=expected:raise ConnectionError('The game changed while locating actors.')
    return Locations(expected,tuple(objects))


def locate_sapien(session,expected,handles,*,authoring=None):
    from .sapien_inspection import check
    handles = tuple(handles)
    def run(client, deadline):
        check(authoring)
        result = world_locations(session, expected, handles, deadline)
        check(authoring)
        return result
    return session._submit_operation(run, timeout=8)


def submit(session, expected, tasks=(), *, states=None, action='', target='', squad='', authoring=None):
    tasks = tuple(tasks)[:MAX_TASKS]

    def run(client, deadline):
        def check_binding():
            if binding(session) != expected:
                raise ConnectionError('The Live View map changed during task inspection.')

        def check():
            check_binding()
            from .sapien_inspection import check as check_authoring
            check_authoring(authoring)

        def request(expression):
            # Authoring commits share this serialized worker. Validate its model
            # at entry/exit, rather than re-encoding a large tree per actor RPC.
            check_binding()
            return client.request(expression, deadline - time.monotonic())

        def integer(expression):
            result = request(expression)
            if result.type_id not in (7, 8) or not isinstance(result.value, int):
                raise ValueError('Reach could not resolve the selected task.')
            return result.value

        check()
        if action == 'RESET':
            request(f'(ai_reset_objective {quote(target)})')
            check()
            return 'Task reset, including its children.'
        if action == 'ASSIGN':
            if request('(ai_enabled)').value is not True:
                raise ValueError('Enable AI in Halo Bridge before assigning a squad.')
            if not integer(f'(ai_living_count {quote(squad)})'):
                request(f'(ai_place {quote(squad)})')
                if not integer(f'(ai_living_count {quote(squad)})'):
                    raise ValueError('The squad did not spawn. Check its starting points and zone set.')
            objective, task = target.split('/', 1)
            if request(f'(ai_set_task {quote(squad)} {quote(objective)} {quote(task)})').value is not True:
                raise ValueError('Reach could not assign this squad to the task.')
            check()
            return f'{squad} assigned to {task}.'
        if action == 'ACTORS':
            handles, count = actor_handles(request, quote(target))
            check()
            return handles, count
        labels = dict(states) if states is not None else {
            integer(f'(begin ai_task_status_{name})'): name.title() for name in STATES}
        result = {}
        for index, reference in tasks:
            status = integer(f'(ai_task_status {quote(reference)})')
            count = integer(f'(ai_task_count {quote(reference)})')
            if count < 0:
                raise ValueError('Reach could not count actors on this task.')
            result[index] = labels.get(status, f'State {status}'), count
        check()
        return labels, result

    return session._submit_operation(run, 8)
