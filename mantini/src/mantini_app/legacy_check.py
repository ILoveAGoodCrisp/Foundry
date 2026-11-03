"""Focused opt-in Reach movement, command entry, boarding and recharge workflow."""
from dataclasses import replace
import json
import sys
import time
import traceback
from PySide6.QtCore import QTimer
from mantini_core import mantini_tasks as tasks, mantini_actor_state as actor_state


def run(app,window,report):
    report.parent.mkdir(parents=True,exist_ok=True); app.setQuitOnLastWindowClosed(False)
    errors,checks=[],[]; window.error=lambda error:errors.append(str(error))
    marine='objects/characters/marine/ai/trooper.character'
    window.setup.update(character=marine,weapon='',variant='',vehicle='',team='human',origin={'x':0.,'y':0.})
    vehicle=tasks.Squad('Vehicle',character=marine,vehicle='objects/vehicles/human/warthog/warthog.vehicle',x=5,y=0,team='covenant')
    base=tasks.TaskSet('Legacy commands','Testing',(),scenario=window.item.scenario,main_count=1,squads=(vehicle,),
        points=(tasks.NamedPoint('near',x=2,y=0),tasks.NamedPoint('deploy',x=4,y=-3,z=.1,use_xyz=True)))
    phase,deadline='ready',time.monotonic()+170
    future=outcome=None; pending_seen=False
    timer=QTimer(window); timer.setInterval(100)

    def start(rows):
        window.item=replace(base,tasks=tuple(rows)); window.render(); window.run_tasks()

    def done():
        if not window.live.job or not window.live.job.done: return False
        assert window.live.job.status=='Task set finished',window.live.job.status
        return True

    def finish(result):
        nonlocal phase,deadline,outcome
        outcome,phase,deadline=result,'closing',time.monotonic()+30
        window.live_action('close_tool')

    def step():
        nonlocal phase,deadline,future,pending_seen
        try:
            state=window.live.state
            if phase=='closing':
                if not window.live_actions:
                    timer.stop(); report.write_text(json.dumps(outcome,indent=2)+'\n')
                    window.undo.clear(); window.close()
                    def closed():
                        if window.isVisible(): QTimer.singleShot(50,closed)
                        else: app.exit(0 if outcome['ok'] else 1)
                    closed()
                elif time.monotonic()>deadline: raise TimeoutError('Closing TagTest timed out')
                return
            if errors or state.error: raise RuntimeError('; '.join(errors) or state.error)
            if time.monotonic()>deadline: raise TimeoutError(phase+': '+state.status)
            if window.live_actions or state.busy: return
            if phase=='ready' and state.ready:
                start((tasks.Task('EXIT_VEHICLE',target='Vehicle'),tasks.Task('WAIT',ticks=60),
                    tasks.Task('BRAINDEAD',target='Vehicle'),tasks.Task('INVULNERABLE',target='Vehicle'),
                    tasks.Task('GO_TO',point='near',value='0.5',wait=True),
                    tasks.Task('GO_TO_VEHICLE',vehicle='Vehicle',seat='warthog_d',wait=True,timeout_ticks=1200)))
                phase,deadline='entry',time.monotonic()+60
            elif phase=='entry' and done():
                checks.append('GO_TO throttle and command-script vehicle approach/entry complete with seating verification')
                # Marines have no Warthog boarding animations; Elite does.
                window.setup['character']='objects/characters/elite/ai/elite.character'
                start((tasks.Task('INVULNERABLE'),
                    tasks.Task('ENTER_IMMEDIATE',target='Vehicle',vehicle='Vehicle',seat='warthog_d',wait=True),
                    tasks.Task('BOARD_VEHICLE',vehicle='Vehicle',value='warthog_b_d',seat='warthog_d',wait=True,timeout_ticks=1500)))
                phase,deadline='boarding',time.monotonic()+65
            elif phase=='boarding' and done():
                checks.append('occupied Warthog boarding: approach boarding seat, board and verify destination')
                window.live_action('control','SPEED',speed=3)
                phase='equipment_start'
            elif phase=='equipment_start':
                start((tasks.Task('EQUIPMENT_PROFILE',value='mantini_drop_shield'),
                    tasks.Task('EQUIPMENT_TARGET',point='deploy',number=1,wait=True,timeout_ticks=3000),
                    tasks.Task('EQUIPMENT_TARGET',point='deploy',number=1,wait=True,timeout_ticks=3000)))
                phase,deadline='equipment',time.monotonic()+90
            elif phase=='equipment':
                rig=getattr(getattr(window.live.session,'_mantini_state',None),'rig',None)
                pending_seen |= bool(rig and rig.equipment_pending)
                if done():
                    assert pending_seen,'Second activation did not exercise recharge waiting'
                    session=window.live.session
                    future=session._submit_operation(lambda client,end:actor_state.inventory(session,client,end,rig.actor_handle),5)
                    phase='inventory'
            elif phase=='inventory' and future.done():
                inventory=future.result(); assert inventory and inventory.spawned and inventory.spawned.kind==2
                checks.append('two targeted Drop Shield activations; second waits for full recharge and creates a new deployable')
                window.live_action('stop',remove=True); phase='removed'
            elif phase=='removed' and not state.preview:
                checks.append('owned preview cleanup after movement/boarding/equipment')
                finish(dict(ok=True,frozen=bool(getattr(sys,'frozen',False)),checks=checks))
        except Exception:
            if phase=='closing':
                timer.stop(); report.write_text(json.dumps(dict(ok=False,error=traceback.format_exc()),indent=2)); app.exit(1)
            else: finish(dict(ok=False,phase=phase,checks=checks,error=traceback.format_exc()))
    timer.timeout.connect(step); timer.start(); window.launch_tool()
