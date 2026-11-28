"""Explicit, opt-in Reach workflow check used by tests/reach_live.py.

Launches only its own TagTest, checks real actions through the window's handlers,
and closes that child on both success and failure. Never edits scenario tags.
"""
from dataclasses import replace
import json
from pathlib import Path
import sys
import time
import traceback

from PySide6.QtCore import QTimer
from mantini_core import mantini_tasks as tasks


def run(app, window, report):
    report.parent.mkdir(parents=True, exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    # No dialogs may stall an unattended check; the failure is captured below.
    errors = []
    window.error = lambda error: errors.append(str(error))
    window.setup.update(character='objects/characters/marine/ai/trooper.character', weapon='',
        variant='', team='human', weapon_up=True,
        origin={'x': 0.0, 'y': 0.0}, destination={'x': 3.0, 'y': 0.0})
    window.item = replace(window.item, main_count=2)
    window.render()
    phase = 'ready'
    deadline = time.monotonic() + 170
    results = []
    future = None
    first_tick = connection_before = None
    paused_at = 0
    outcome = None
    timer = QTimer(window)
    timer.setInterval(100)

    def finish(result):
        nonlocal phase, outcome, deadline
        outcome = result
        phase = 'closing'
        deadline = time.monotonic() + 30
        window.live_action('close_tool')

    def step():
        nonlocal phase, deadline, future, first_tick, paused_at, connection_before
        try:
            state = window.live.state
            if phase == 'closing':
                if not window.live_actions:
                    timer.stop()
                    report.write_text(json.dumps(outcome, indent=2) + '\n')
                    window.undo.clear()
                    window.close()
                    def wait_closed():
                        if window.isVisible():
                            QTimer.singleShot(50, wait_closed)
                        else:
                            app.exit(0 if outcome['ok'] else 1)
                    wait_closed()
                elif time.monotonic() > deadline:
                    raise TimeoutError('Closing owned TagTest timed out')
                return
            if errors:
                raise RuntimeError('; '.join(errors))
            if state.error:
                raise RuntimeError(state.error)
            if time.monotonic() > deadline:
                raise TimeoutError(phase + ': ' + state.status)
            if window.live_actions or state.busy:
                return
            if phase == 'ready' and state.ready and state.ai_ignore_player is True:
                results.append('launch and map readiness')
                assert all(check.isChecked() for check in window.ignore_player_widgets)
                results.append('AI Ignore Player enabled by default; engine accepted command')
                window.ignore_player_widgets[0].click()
                phase = 'ignore_off'
            elif phase == 'ignore_off' and state.ai_ignore_player is False:
                assert not any(check.isChecked() for check in window.ignore_player_widgets)
                window.load_map(True)
                phase, deadline = 'ignore_off_reset', time.monotonic() + 90
            elif phase == 'ignore_off_reset' and state.ready and state.ai_ignore_player is False:
                results.append('AI Ignore Player off toggle and reset reapply; engine accepted commands')
                window.ignore_player_widgets[-1].click()
                phase = 'ignore_on'
            elif phase == 'ignore_on' and state.ai_ignore_player is True:
                assert all(check.isChecked() for check in window.ignore_player_widgets)
                results.append('AI Ignore Player on toggle; Simple/Advanced controls synchronized')
                window.create_preview()
                phase, deadline = 'created', time.monotonic() + 40
            elif phase == 'created' and state.preview:
                rig = window.live.session._mantini_state.rig
                assert rig.actor_handle is not None and len(rig.children) == 1
                assert rig.children[0].actor_handle is not None
                results.append('two-actor User Squad spawn')
                window.run_tasks()
                phase, deadline = 'job', time.monotonic() + 60
            elif phase == 'job' and window.live.job and window.live.job.done:
                assert window.live.job.status == 'Task set finished', window.live.job.status
                results.append('loaded preset played to completion')
                window.item = replace(window.item, tasks=(tasks.Task('WAIT', ticks=60),), loop=True)
                window.run_tasks()
                phase, deadline = 'loop', time.monotonic() + 20
            elif phase == 'loop' and window.live.job and window.live.job.phase == 'WAIT':
                window.live_action('control', 'SPEED', speed=0)
                phase = 'pause'
            elif phase == 'pause':
                future = window.live.session.submit('(game_tick_get)')
                phase = 'first_tick'
            elif phase == 'first_tick' and future.done():
                first_tick = future.result().value
                paused_at = time.monotonic()
                phase = 'pause_wait'
            elif phase == 'pause_wait' and time.monotonic() - paused_at > .8:
                future = window.live.session.submit('(game_tick_get)')
                phase = 'second_tick'
            elif phase == 'second_tick' and future.done():
                assert future.result().value == first_tick, 'Game ticks advanced while paused'
                results.append('game-tick pause')
                window.live_action('stop')
                phase = 'stopped'
            elif phase == 'stopped':
                assert not state.running
                window.live_action('control', 'SPEED', speed=1)
                window.live_action('stop', remove=True)
                phase = 'removed'
            elif phase == 'removed' and not state.preview:
                results.append('stop while paused / resume / owned preview removal')
                window.load_map(True)
                phase, deadline = 'reset', time.monotonic() + 90
            elif phase == 'reset' and state.ready and state.ai_ignore_player is True:
                results.append('map reset readiness; AI Ignore Player on reapplied')
                window.run_tasks()
                phase, deadline = 'before_reconnect', time.monotonic() + 30
            elif phase == 'before_reconnect' and window.live.job and window.live.job.phase == 'WAIT':
                connection_before = window.live.session.info().connections
                window.live_action('reconnect')
                phase, deadline = 'reconnect', time.monotonic() + 45
            elif (phase == 'reconnect' and state.ready and state.ai_ignore_player is True
                  and window.live.session.info().connections > connection_before):
                assert not state.running and (window.live.job is None or window.live.job.done)
                results.append('reconnected to the owned TagTest, stopped the active job and reapplied AI settings')
                window.live_action('stop', remove=True)
                phase, deadline = 'reconnect_cleanup', time.monotonic() + 35
            elif phase == 'reconnect_cleanup' and not state.preview:
                results.append('removed owned preview after reconnecting')
                window.set_theme('dark')
                window.grab().save(str(report.parent / 'live-dark.png'))
                finish({'ok': True, 'frozen': bool(getattr(sys, 'frozen', False)),
                        'pid': state.pid, 'checks': results})
        except Exception:
            if phase == 'closing':
                timer.stop()
                report.write_text(json.dumps({'ok': False, 'error': traceback.format_exc()}, indent=2))
                app.exit(1)
            else:
                finish({'ok': False, 'checks': results, 'phase': phase, 'error': traceback.format_exc()})
    timer.timeout.connect(step)
    timer.start()
    window.launch_tool()
