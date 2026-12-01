"""Opt-in packaged authored-squad workflow, using a caller-supplied fixture."""
import json
import sys
import time
import traceback
from PySide6.QtCore import QTimer
from . import scenario_playback


def run(app, window, report):
    app.setQuitOnLastWindowClosed(False)
    report.parent.mkdir(parents=True, exist_ok=True)
    errors, checks = [], []
    window.error = lambda error: errors.append(str(error))
    window.setup['scenario_squad'] = 'mantini_user'
    window.render_setup()
    phase, deadline, outcome = 'ready', time.monotonic()+160, None
    timer = QTimer(window); timer.setInterval(100)
    def finish(result):
        nonlocal phase, deadline, outcome
        outcome, phase, deadline = result, 'closing', time.monotonic()+30
        window.live_action('close_tool')
    def step():
        nonlocal phase, deadline
        try:
            state = window.live.state
            if phase == 'closing':
                if not window.live_actions:
                    timer.stop();report.write_text(json.dumps(outcome,indent=2))
                    window.undo.clear();window.close()
                    def close():
                        if window.isVisible():QTimer.singleShot(50,close)
                        else:app.exit(0 if outcome['ok'] else 1)
                    close()
                elif time.monotonic()>deadline:raise TimeoutError('Close timed out')
                return
            if errors or state.error:raise RuntimeError('; '.join(errors) or state.error)
            if time.monotonic()>deadline:raise TimeoutError(phase+': '+state.status)
            if window.live_actions or state.busy:return
            if phase=='ready' and state.ready:
                assert state.playback
                assert 'mantini_user' in scenario_playback.catalog(window.project,window.item.scenario)
                window.live_action('preview',dict(window.setup),window.item,callback=window.accept_character)
                phase='preview'
            elif phase=='preview':
                handles=window.live.authored.owned['User Squad'].handles
                assert len(handles)==2 and len(set(handles))==2
                checks.append('GUI scenario binding, two actors and animation metadata')
                window.live_action('run',dict(window.setup),window.item,callback=window.accept_character)
                phase,deadline='playback',time.monotonic()+90
            elif phase=='playback' and window.live.job.done:
                assert window.live.job.status=='Task set finished',window.live.job.status
                checks.append('packaged multiple-squad animation/wait/teleport/flag playback')
                window.live_action('stop',remove=True);phase='remove'
            elif phase=='remove':
                assert not window.live.authored.owned
                checks.append('owned preview cleanup')
                for theme in ('light','dark'):
                    window.set_theme(theme);app.processEvents();window.grab().save(str(report.parent/(window.project.game+'-'+theme+'.png')))
                finish(dict(ok=True,frozen=bool(getattr(sys,'frozen',False)),game=window.project.game,checks=checks))
        except Exception:
            if phase=='closing':
                timer.stop();report.write_text(json.dumps(dict(ok=False,error=traceback.format_exc())));app.exit(1)
            else:finish(dict(ok=False,phase=phase,checks=checks,error=traceback.format_exc()))
    timer.timeout.connect(step);timer.start();window.launch_tool()
