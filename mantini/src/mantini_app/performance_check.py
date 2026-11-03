"""Opt-in real Reach cast check, driven through the Performance tab."""
import json
import sys
import time
import traceback

from PySide6.QtCore import QTimer


def run(app, window, report):
    report.parent.mkdir(parents=True, exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    panel = window.performances
    window.set_mode('advanced')
    window.tabs.setCurrentIndex(5)
    panel.scenario.setText(window.item.scenario)
    panel.camera.setChecked(False)
    errors, checks = [], []
    window.error = lambda error: errors.append(str(error))
    phase = 'open'
    deadline = time.monotonic() + 180
    result = None
    timer = QTimer(window)
    timer.setInterval(100)

    def finish(outcome):
        nonlocal phase, result, deadline
        result, phase, deadline = outcome, 'closing', time.monotonic() + 30
        window.live_action('close_tool')

    def step():
        nonlocal phase, deadline
        try:
            state = window.live.state
            if phase == 'closing':
                if not window.live_actions:
                    timer.stop()
                    report.write_text(json.dumps(result, indent=2) + '\n')
                    window.undo.clear()
                    window.close()
                    def closed():
                        if window.isVisible():
                            QTimer.singleShot(50, closed)
                        else:
                            app.exit(0 if result['ok'] else 1)
                    closed()
                elif time.monotonic() > deadline:
                    raise TimeoutError('Closing owned TagTest timed out')
                return
            if errors or state.error:
                raise RuntimeError('; '.join(errors) or state.error)
            if time.monotonic() > deadline:
                raise TimeoutError(phase + ': ' + panel.status.text() + '; ' + state.status)
            if panel.pending or window.live_actions or state.busy:
                return
            if phase == 'open' and panel.state:
                index = panel.state['names'].index('standalone_cast_check')
                panel.call('navigate', ['thespian'], index)
                phase = 'selected'
            elif phase == 'selected':
                assert len(panel.cast_rows) == 2
                panel.control('LOAD')
                phase = 'loaded'
            elif phase == 'loaded' and state.ready:
                checks.append('Performance tab opened saved scenario and launched its own Reach TagTest')
                panel.control('PREVIEW')
                phase, deadline = 'cast', time.monotonic() + 60
            elif phase == 'cast' and state.preview:
                rig = window.live.session._mantini_state.rig
                assert rig.owner == panel.state['owner'] and len(rig.children) == 1
                assert rig.actor_handle is not None and rig.children[0].actor_handle is not None
                checks.append('two-role preview cast created at saved XYZ origin')
                panel.control('PLAY')
                phase = 'played'
            elif phase == 'played' and window.live.session._mantini_state.rig.performance_id is not None:
                checks.append('performance_new / cast_squad_in_performance / performance_begin completed')
                panel.stop()
                phase = 'stopped'
            elif phase == 'stopped':
                rig = window.live.session._mantini_state.rig
                assert rig.performance_id is None and state.preview
                checks.append('owned preview performance stopped; actors retained')
                window.set_theme('dark')
                panel.pages.setCurrentIndex(1)
                window.grab().save(str(report.parent / 'cast-live.png'))
                window.live_action('stop', remove=True)
                phase = 'removed'
            elif phase == 'removed' and not state.preview:
                checks.append('owned cast removed')
                finish({'ok': True, 'frozen': bool(getattr(sys, 'frozen', False)), 'pid': state.pid, 'checks': checks})
        except Exception:
            if phase == 'closing':
                timer.stop()
                report.write_text(json.dumps({'ok': False, 'error': traceback.format_exc()}, indent=2))
                app.exit(1)
            else:
                finish({'ok': False, 'checks': checks, 'phase': phase, 'error': traceback.format_exc()})
    timer.timeout.connect(step)
    timer.start()
    panel.open_scenario()
