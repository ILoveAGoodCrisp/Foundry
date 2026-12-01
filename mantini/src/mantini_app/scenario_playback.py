"""H3/ODST playback of authored squads. Never writes scenario definitions.

Squads are claimed only while empty. Salted object handles and map identity
guard operations; jobs stop on connection changes. Unrelated AI is never
erased. This adapter deliberately rejects tasks without a verified implementation.
"""
from dataclasses import dataclass
from pathlib import Path
import time

from foundry_runtime.tags.backend import TagDocument, read_only_tags
from foundry_runtime.reach_model import quote
from mantini_core import remote_mantini as runtime, mantini_tasks as tasks, mantini_live

GAMES = frozenset({'halo3', 'halo3odst'})
KINDS = frozenset({'WAIT', 'ANIMATION', 'ANIMATION_LOOP', 'STOP_ANIMATION', 'WEAPON_UP',
    'INVULNERABLE', 'BRAINDEAD', 'TEAM', 'SHIELD', 'TELEPORT', 'TELEPORT_START',
    'TELEPORT_DESTINATION', 'PRINT', 'EQUIPMENT_PROFILE', 'SET_OBJECTIVE', 'SET_TASK'})


def catalog(project, scenario):
    from .resources import scenario_tag
    scenario = scenario_tag(scenario)
    path = runtime.tag_path(project.tags_root, scenario, 'scenario')
    with read_only_tags(), TagDocument(path, tags_root=project.tags_root, game=project.game, must_exist=True) as doc:
        root = doc.tag.root()
        palette = doc.block(root, 'character palette')
        result = {}
        for squad in doc.block(root, 'squads'):
            name = str(doc.value(squad, 'name') or '')
            if not name:
                continue
            indices = []
            if project.game == 'halo3':
                for fireteam in doc.block(squad, 'fire-teams'):
                    indices.append(doc.value(fireteam, 'character type'))
                    indices.extend(doc.value(p, 'character type') for p in doc.block(fireteam, 'starting locations'))
            else:
                designer = doc.required_field(squad, 'designer').as_struct()
                for cell in doc.block(designer, 'cells'):
                    for choice in doc.block(cell, 'character type'):
                        indices.append(doc.value(choice, 'character type'))
                indices.extend(doc.value(p, 'character type') for p in doc.block(squad, 'spawn points'))
            characters = []
            for index in indices:
                if isinstance(index, int) and 0 <= index < len(palette):
                    ref = doc.reference(palette[index], 'reference')
                    if ref is not None:
                        characters.append(Path(ref.RelativePathWithExtension).as_posix())
            if name in result:
                raise ValueError('Duplicate scenario squad name: ' + name)
            result[name] = tuple(dict.fromkeys(characters))
        return result


@dataclass
class Owned:
    name: str
    handles: tuple = ()


class Preview:
    def __init__(self, session, project, scenario):
        self.session, self.project, self.scenario = session, project, scenario
        self.owned = {}
        self.connections = session.info().connections
        self.identity = self.map_identity()
        self.last_tick = None
        self.infos = {}

    def map_identity(self):
        loaded = mantini_live.loaded_map(self.session)
        return loaded.name, loaded.datum, loaded.address

    def request(self, client, deadline, text):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('Scenario playback operation timed out')
        return client.request(text, left)

    def check(self, client, deadline):
        if self.map_identity() != self.identity:
            self.owned.clear()
            raise ValueError('Map or connection changed; create the preview again')
        self.connections = self.session.info().connections
        tick = self.request(client, deadline, '(game_tick_get)').value
        if self.last_tick is not None and tick < self.last_tick:
            self.owned.clear()
            raise ValueError('Map reset; create the preview again')
        self.last_tick = tick
        return tick

    def handles(self, client, deadline, name):
        count = self.request(client, deadline, f'(list_count (ai_actors {quote(name)}))').value
        if not 0 <= count <= 64:
            raise ValueError('Unexpected actor count for ' + name)
        return tuple(self.request(client, deadline, self.object(name, i)).raw_value for i in range(count))

    @staticmethod
    def object(name, index):
        return f'(list_get (ai_actors {quote(name)}) {index})'

    def verify(self, client, deadline, alias, *, allow_missing=False):
        item = self.owned.get(alias)
        if item is None:
            raise ValueError('Spawn the scenario squad first: ' + alias)
        current = self.handles(client, deadline, item.name)
        if not set(current) <= set(item.handles):
            raise ValueError('Squad contains actors not created by this preview: ' + item.name)
        if not allow_missing and (not current or set(current) != set(item.handles)):
            raise ValueError('A preview actor was removed or replaced; respawn ' + alias)
        return item, current

    def submit(self, action, *args):
        def operation(client, deadline):
            self.check(client, deadline)
            return getattr(self, '_' + action)(client, deadline, *args)
        return self.session._submit_operation(operation, 12)

    def _remove(self, client, deadline):
        for alias in tuple(self.owned):
            item, current = self.verify(client, deadline, alias, allow_missing=True)
            if current:
                self.request(client, deadline, f'(ai_erase {quote(item.name)})')
            del self.owned[alias]
        return 'Preview removed'

    def _spawn(self, client, deadline, bindings, weapon_up):
        if self.request(client, deadline, '(begin game_speed)').value <= 0:
            raise ValueError('Resume simulation before spawning a squad')
        # Validate every unowned squad before removing an existing preview.
        owned_names = {item.name for item in self.owned.values()}
        for alias, name, count in bindings:
            if name not in owned_names and self.handles(client, deadline, name):
                raise ValueError(f'{name} already has actors. Use an empty squad with Initially Placed off.')
        self._remove(client, deadline)
        try:
            for alias, name, count in bindings:
                self.request(client, deadline, f'(ai_place {quote(name)} {count})')
                self.owned[alias] = Owned(name)
                limit = min(deadline, time.monotonic()+4)
                while True:
                    handles = self.handles(client, deadline, name)
                    self.owned[alias].handles = handles
                    if len(handles) == count:
                        break
                    if time.monotonic() >= limit:
                        raise ValueError(f'{name}: requested {count} actors, spawned {len(handles)}. Check spawn counts, conditions and tag references.')
                    time.sleep(.03)
                self.request(client, deadline, f'(ai_force_active {quote(name)} TRUE)')
                self.request(client, deadline, f'(ai_set_weapon_up {quote(name)} {str(weapon_up).upper()})')
        except Exception:
            self._remove(client, deadline)
            raise
        return 'Preview created from scenario squads'

    def _stop(self, client, deadline):
        for alias in self.owned:
            item, handles = self.verify(client, deadline, alias, allow_missing=True)
            for i in range(len(handles)):
                self.request(client, deadline, f'(unit_stop_custom_animation (unit {self.object(item.name, i)}))')
        return 'Tasks stopped; preview retained'

    def _sample(self, client, deadline):
        remaining = 0
        for alias in self.owned:
            item, handles = self.verify(client, deadline, alias)
            for i in range(len(handles)):
                remaining = max(remaining, self.request(client, deadline,
                    f'(unit_get_custom_animation_time (unit {self.object(item.name, i)}))').value)
        return self.last_tick, remaining

    def _task(self, client, deadline, task, points):
        if task.kind == 'PRINT':
            return self.request(client, deadline, f'(print {quote(task.value)})').value
        item, handles = self.verify(client, deadline, task.target)
        q, enabled = quote(item.name), str(task.enabled).upper()
        expressions = []
        functions = {'WEAPON_UP':'ai_set_weapon_up', 'INVULNERABLE':'ai_cannot_die', 'BRAINDEAD':'ai_braindead'}
        if task.kind in functions:
            expressions.append(f'({functions[task.kind]} {q} {enabled})')
        elif task.kind == 'TEAM':
            expressions.append(f'(ai_set_team {q} {quote(task.value)})')
        elif task.kind in {'TELEPORT', 'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            name = {'TELEPORT_START':'@origin', 'TELEPORT_DESTINATION':'@destination'}.get(task.kind, task.point)
            expressions.append(f'(ai_teleport {q} {quote(points[name])})')
        elif task.kind in {'SET_OBJECTIVE', 'SET_TASK'}:
            expressions.append(f'(ai_set_objective {q} {quote(task.objective)})' if task.kind == 'SET_OBJECTIVE' else
                               f'(ai_set_task {q} {quote(task.objective)} {quote(task.scenario_task)})')
        else:
            for i in range(len(handles)):
                obj = self.object(item.name, i); unit = f'(unit {obj})'
                if task.kind in tasks.ANIMATION_TASKS:
                    info = self.infos[task.target]
                    function = 'custom_animation_loop' if task.kind == 'ANIMATION_LOOP' else 'custom_animation'
                    graph = quote(info.graph.removesuffix('.model_animation_graph')).replace('/', '\\')
                    expressions.append(f'({function} {unit} {graph} {quote(task.animation)} TRUE)')
                elif task.kind == 'STOP_ANIMATION': expressions.append(f'(unit_stop_custom_animation {unit})')
                elif task.kind == 'SHIELD': expressions.append(f'(object_set_shield_normalized {obj} {task.number:.9g})')
                elif task.kind == 'EQUIPMENT_PROFILE': expressions.append(f'(unit_add_equipment {unit} {quote(task.value)} {enabled} FALSE)')
                else: raise ValueError('Unsupported scenario playback task: ' + task.label)
        for expression in expressions:
            result = self.request(client, deadline, expression)
            if task.kind in tasks.ANIMATION_TASKS | {'SET_OBJECTIVE', 'SET_TASK'} and result.type_id == 5 and not result.value:
                raise ValueError('TagTest rejected ' + task.label)
        return self.last_tick


def prepare(preview, setup, item):
    item.validate()
    plan = tasks.execution_plan(item)
    unsupported = sorted({t.label for t in plan.tasks if t.kind not in KINDS})
    if unsupported:
        raise ValueError('Not yet supported in H3/ODST playback: ' + ', '.join(unsupported))
    if item.restart_on_death or item.respawn_each_pass:
        raise ValueError('Automatic respawn/recovery is not yet supported in H3/ODST playback')
    definitions = catalog(preview.project, preview.scenario)
    main = setup.get('scenario_squad', '').strip()
    aliases = {'User Squad': main}
    aliases.update({t.target:t.target for t in plan.tasks if t.target != 'User Squad'})
    if len(set(aliases.values())) != len(aliases):
        raise ValueError('Each task target must use a different scenario squad')
    bindings, infos = [], {}
    for alias, name in aliases.items():
        if not name or name not in definitions:
            raise ValueError('Choose an existing Scenario Squad' if alias == 'User Squad' else 'Scenario squad is missing: ' + name)
        count = item.main_count if alias == 'User Squad' else next((s.count for s in item.squads if s.name == alias), 1)
        bindings.append((alias, name, count))
        characters = definitions[name]
        animations = [t for t in plan.tasks if t.target == alias and t.kind in tasks.ANIMATION_TASKS]
        if animations:
            if len(characters) != 1:
                raise ValueError(f'{name}: animation playback needs a squad with one character type')
            infos[alias] = runtime.read_character(preview.project.tags_root, characters[0], game=preview.project.game)
            for task in animations:
                if task.animation not in infos[alias].animations:
                    raise ValueError(f'{name}: animation is missing: {task.animation}')
    available = {p.name for p in runtime.read_points(preview.project.tags_root, preview.scenario, game=preview.project.game)}
    points = {name:name for name in available}
    for point in item.points:
        if point.use_scenario and point.name in available:
            points[point.name] = point.name
    for key, fallback in (('origin','ps_reference/ai_spawn'), ('destination','ps_mantini_test/destination')):
        value = setup.get(key, {})
        name = value.get('scenario_reference', '') or fallback
        if name in available:
            points['@'+key] = name
    for task in plan.tasks:
        if task.kind in {'TELEPORT', 'TELEPORT_START', 'TELEPORT_DESTINATION'}:
            name = {'TELEPORT_START':'@origin', 'TELEPORT_DESTINATION':'@destination'}.get(task.kind, task.point)
            if name not in points:
                raise ValueError('Choose an authored scenario point for ' + task.label)
    if item.loop and item.reset_position and '@origin' not in points:
        raise ValueError('Loop Reset Position needs an authored origin point; choose it in Map Setup or disable Reset Position')
    if item.loop and not any(t.kind == 'ANIMATION' or t.kind == 'WAIT' and t.ticks > 0 for t in tasks.execution_plan(item, repeating=True).tasks):
        raise ValueError('Add a positive Sleep or Play Animation to the repeated tasks')
    objective_tasks = [t for t in plan.tasks if t.kind in {'SET_OBJECTIVE', 'SET_TASK'}]
    if objective_tasks:
        objectives = runtime.read_objectives(preview.project.tags_root, preview.scenario, game=preview.project.game)
        for task in objective_tasks:
            if task.objective not in objectives or task.kind == 'SET_TASK' and task.scenario_task not in objectives[task.objective]:
                raise ValueError('Scenario objective/task is missing or ambiguous: ' + task.objective + '/' + task.scenario_task)
    profiles = [t.value for t in plan.tasks if t.kind == 'EQUIPMENT_PROFILE']
    if profiles:
        from .resources import scenario_names
        names = scenario_names(preview.project, preview.scenario, 'player starting profile')
        if any(name not in names for name in profiles):
            raise ValueError('A requested player starting profile is missing from this scenario')
    preview.infos = infos
    return plan, tuple(bindings), points


class Job:
    def __init__(self, preview, setup, item):
        self.preview = preview
        self.connections = preview.session.info().connections
        self.task_set, self.bindings, self.points = prepare(preview, setup, item)
        self.repeat = tasks.execution_plan(item, repeating=True)
        self.index, self.cycle, self.done = 0, 1, False
        self.started = None
        self.phase, self.status = 'spawn', 'Creating scenario squads…'
        self.future = preview.submit('spawn', self.bindings, setup.get('weapon_up', True))

    def stop(self, *, remove=False):
        self.done = True
        self.status = 'Stopping…'
        return self.preview.submit('remove' if remove else 'stop')

    def pump(self):
        if self.done: return
        info = self.preview.session.info()
        if info.state != 'connected' or info.connections != self.connections:
            self.future.cancel()
            self.done, self.status = True, 'Connection changed; tasks stopped without replay. Reconnect, then Stop or Run again.'
            return
        if not self.future.done(): return
        try:
            value = self.future.result()
            if self.phase == 'failed_cleanup':
                self.done, self.status = True, self.failure
                return
            if self.phase == 'animation_command':
                self.phase = 'wait'; self.future = self.preview.submit('sample'); return
            if self.phase in {'spawn','reset','task'}:
                if self.phase == 'task': self.index += 1
                self.phase = 'next'; self.future = self.preview.submit('sample'); return
            tick, remaining = value
            if self.phase == 'wait':
                task = self.task_set.tasks[self.index]
                if (task.kind == 'WAIT' and tick-self.started < task.ticks or
                    task.kind == 'ANIMATION' and (tick <= self.started or remaining > 0)):
                    self.future = self.preview.submit('sample'); return
                self.index += 1
            if self.index >= len(self.task_set.tasks):
                if not self.task_set.loop or self.task_set.repeat_count and self.cycle >= self.task_set.repeat_count:
                    self.done, self.status = True, 'Task set finished'; return
                self.task_set = self.repeat; self.index = 0; self.cycle += 1
                if self.task_set.reset_position:
                    self.future = self.preview.submit('task', tasks.Task('TELEPORT_START'), self.points); self.phase = 'reset'; return
            task = self.task_set.tasks[self.index]
            self.status = f'{self.index+1}/{len(self.task_set.tasks)} · {task.label} · Pass {self.cycle}'
            self.started = tick
            if task.kind == 'WAIT': self.future = self.preview.submit('sample'); self.phase = 'wait'
            else:
                self.future = self.preview.submit('task', task, self.points)
                self.phase = 'animation_sent' if task.kind == 'ANIMATION' else 'task'
            if self.phase == 'animation_sent':
                # The next pump consumes command completion before sampling time.
                self.phase = 'animation_command'
        except Exception as exc:
            if self.phase == 'failed_cleanup':
                self.done, self.status = True, self.failure + '; cleanup: ' + str(exc)
            else:
                self.failure = 'Stopped: ' + str(exc)
                self.status = self.failure
                self.phase = 'failed_cleanup'
                self.future = self.preview.submit('stop')

