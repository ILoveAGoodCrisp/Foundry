"""Opt-in real older-game map/control check. Never edits scenario tags."""
import json
import sys
import time
import traceback
from dataclasses import asdict
from PySide6.QtCore import QTimer


def run(app, window, report):
    report.parent.mkdir(parents=True, exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    errors, checks = [], []
    window.error = lambda error: errors.append(str(error))
    phase, deadline, outcome = 'ready', time.monotonic()+180, None
    progress = None
    timer = QTimer(window); timer.setInterval(100)

    def finish(result):
        nonlocal phase, deadline, outcome
        outcome, phase, deadline = result, 'closing', time.monotonic()+30
        window.live_action('close_tool')

    def step():
        nonlocal phase, deadline, progress
        try:
            state = window.live.state
            current = phase, state.status, state.map_name, state.connection
            if current != progress:
                progress = current
                report.with_suffix('.progress.json').write_text(json.dumps(dict(phase=phase, state=asdict(state)), indent=2), encoding='utf-8')
            if phase == 'closing':
                if not window.live_actions:
                    timer.stop(); report.write_text(json.dumps(outcome, indent=2)+'\n', encoding='utf-8')
                    window.undo.clear(); window.close()
                    def closed():
                        if window.isVisible(): QTimer.singleShot(50, closed)
                        else: app.exit(0 if outcome['ok'] else 1)
                    closed()
                elif time.monotonic() > deadline: raise TimeoutError('Closing TagTest timed out')
                return
            if errors or state.error: raise RuntimeError('; '.join(errors) or state.error)
            if time.monotonic() > deadline: raise TimeoutError(phase+': '+state.status)
            if window.live_actions or state.busy: return
            if phase == 'ready' and state.ready and state.ai_ignore_player is True:
                assert state.playback == (window.project.game in {'halo3', 'halo3odst'})
                if not state.playback:
                    assert not window.simple.run_button.isEnabled()
                    assert all(not w.isEnabled() for w, requirement, _ in window.live_widgets if requirement == 'create')
                checks.append('verified launch, native loaded-map detection, advancing ticks, default AI Ignore Player and preview capability gating')
                window.live_action('set_ignore_player', False); phase='ignore'
            elif phase == 'ignore':
                assert state.ai_ignore_player is False
                window.live_action('set_ignore_player', True)
                window.live_action('control', 'FREE_CAMERA'); phase='camera'
            elif phase == 'camera':
                window.live_action('control', 'PLAYER_CAMERA')
                window.live_action('control', 'SPEED', speed=.5)
                window.live_action('refresh_debug'); phase='speed'
            elif phase == 'speed':
                assert dict(state.debug_values)['speed'] == .5
                checks.append('AI toggle, free/player camera commands and speed readback')
                window.live_action('control', 'SPEED', speed=0)
                window.live_action('refresh_debug'); phase='paused'
            elif phase == 'paused':
                assert dict(state.debug_values)['speed'] == 0
                window.live_action('control', 'SPEED', speed=1)
                window.live_action('load_map', window.item.scenario, reset=True)
                phase, deadline = 'reset', time.monotonic()+90
            elif phase == 'reset' and state.ready and state.ai_ignore_player is True:
                checks.append('pause/readback/resume, map reset and AI setting reapplied')
                finish(dict(ok=True, game=window.project.game, frozen=bool(getattr(sys, 'frozen', False)), checks=checks))
        except Exception:
            if phase == 'closing':
                timer.stop(); report.write_text(json.dumps(dict(ok=False, error=traceback.format_exc()), indent=2), encoding='utf-8'); app.exit(1)
            else: finish(dict(ok=False, game=window.project.game, phase=phase, checks=checks, state=asdict(state), error=traceback.format_exc()))
    timer.timeout.connect(step); timer.start(); window.launch_tool()
