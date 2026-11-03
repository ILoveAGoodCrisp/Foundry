"""Opt-in real Simple-view sequence and timed animation-loop playback check."""
from dataclasses import replace
import json
import sys
import time
import traceback

from PySide6.QtCore import QTimer


def run(app,window,report):
    report.parent.mkdir(parents=True,exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    errors,checks=[],[]
    window.error=lambda error:errors.append(str(error))
    window.setup.update(character='objects/characters/marine/ai/trooper.character',weapon='',variant='',vehicle='',
        team='human',origin={'x':0.,'y':0.})
    window.item=replace(window.item,loop=False,main_count=1)
    window.render(); window.set_mode('simple')
    simple=window.simple
    simple.action.setCurrentIndex(1)
    before=window.item
    phase,deadline='ready',time.monotonic()+170
    outcome=None
    timer=QTimer(window); timer.setInterval(100)

    def finish(result):
        nonlocal phase,deadline,outcome
        outcome,phase,deadline=result,'closing',time.monotonic()+30
        window.live_action('close_tool')

    def step():
        nonlocal phase,deadline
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
            if state.busy or window.live_actions: return
            if phase=='ready' and state.ready and simple.info:
                indices=[i for i in range(simple.available.count()) if simple.available.item(i).text().endswith(':idle')][:2]
                assert len(indices)==2
                for index in indices:
                    simple.available.setCurrentRow(index); simple.add()
                simple.tick(state,True); assert simple.run_button.isEnabled()
                simple.run_button.click()
                phase,deadline='sequence',time.monotonic()+90
            elif phase=='sequence' and window.live.job and window.live.job.done:
                assert window.live.job.status=='Task set finished',window.live.job.status
                assert len(window.live.job.task_set.tasks)==2 and window.item==before
                checks.append('Simple Play Animations: two selected animations complete in order; loaded job retained')
                simple.action.setCurrentIndex(2)
                name=simple.selected.item(0).text()
                index=next(i for i in range(simple.single.count()) if simple.single.item(i).text()==name)
                simple.single.setCurrentRow(index); simple.seconds.setValue(1.)
                simple.tick(state,True); assert simple.run_button.isEnabled()
                simple.run_button.click(); phase,deadline='timed',time.monotonic()+40
            elif phase=='timed' and window.live.job and window.live.job.done:
                assert window.live.job.status=='Task set finished',window.live.job.status
                assert window.live.session._mantini_state.rig.animation is None
                assert window.item==before
                checks.append('Simple Loop Single Animation: starts loop, waits 30 game ticks and stops animation')
                window.set_theme('dark'); window.grab().save(str(report.parent/'single-live-dark.png'))
                window.change('Loop',loop=True)
                simple.tick(state,True); simple.run_button.click()
                phase,deadline='repeat',time.monotonic()+35
            elif phase=='repeat' and state.cycle>=2 and state.running:
                checks.append('Loop checkbox repeats the timed animation segment')
                window.live_action('stop'); phase='stop'
            elif phase=='stop' and not state.running:
                window.live_action('stop',remove=True); phase='remove'
            elif phase=='remove' and not state.preview:
                checks.append('Stop Tasks and Remove Preview clean up animation playback')
                finish(dict(ok=True,frozen=bool(getattr(sys,'frozen',False)),checks=checks))
        except Exception:
            if phase=='closing':
                timer.stop(); report.write_text(json.dumps(dict(ok=False,error=traceback.format_exc()),indent=2)); app.exit(1)
            else: finish(dict(ok=False,phase=phase,checks=checks,error=traceback.format_exc()))
    timer.timeout.connect(step); timer.start(); window.launch_tool()
