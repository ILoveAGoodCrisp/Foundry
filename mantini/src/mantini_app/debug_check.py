"""Opt-in live readback and real Qt drag check; launched by tests/reach_live.py."""
import json
import sys
import time
import traceback
from dataclasses import replace

from PySide6.QtCore import QEvent, QPointF, QTimer, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QScrollArea
from mantini_core import remote_mantini
from foundry_runtime.reach_model import quote


def run(app, window, report):
    report.parent.mkdir(parents=True, exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    window.setup.update(character='objects/characters/marine/ai/trooper.character', weapon='', variant='',
        team='human', weapon_up=True, origin={'x': 0.0, 'y': 0.0})
    window.render()
    window.set_mode('advanced')
    window.debug.set_auto(True)
    window.debug.expand(True)
    errors, checks, writes = [], [], []
    window.error = lambda error: errors.append(str(error))
    original_blend = window.live._blend_input
    def counted(*args):
        writes.append(args)
        return original_blend(*args)
    window.live._blend_input = counted  # Count real writes; no mocked game replies.
    phase, deadline = 'ready', time.monotonic() + 170
    serial, future, channel, local_bounds = 0, None, '', False
    outcome = None
    last_snapshot = None
    timer = QTimer(window)
    timer.setInterval(100)

    def finish(result):
        nonlocal phase, deadline, outcome
        outcome, phase, deadline = result, 'closing', time.monotonic() + 30
        window.live_action('close_tool')

    def step():
        nonlocal phase, deadline, serial, future, channel, local_bounds, last_snapshot
        try:
            state = window.live.state
            values = dict(state.debug_values)
            snapshot = phase, state.debug_serial
            if phase != 'closing' and snapshot != last_snapshot:
                last_snapshot = snapshot
                diagnostic = {'phase': phase, 'values': values}
                if phase == 'follow':
                    from mantini_core.mantini_camera import read
                    diagnostic['camera'] = repr(read(window.live.session))
                    rig = window.live.session._mantini_state.rig
                    diagnostic['actors'] = [(m.alias, m.actor_handle) for m in (rig, *rig.children)]
                (report.parent / 'progress.json').write_text(json.dumps(diagnostic, indent=2))
            if phase == 'closing':
                if not window.live_actions:
                    timer.stop()
                    report.write_text(json.dumps(outcome, indent=2) + '\n')
                    window.undo.clear(); window.close()
                    def closed():
                        if window.isVisible(): QTimer.singleShot(50, closed)
                        else: app.exit(0 if outcome['ok'] else 1)
                    closed()
                elif time.monotonic() > deadline:
                    raise TimeoutError('Closing owned TagTest timed out')
                return
            if errors or state.error:
                raise RuntimeError('; '.join(errors) or state.error)
            if future is not None and future.done():
                future.result()
            if time.monotonic() > deadline:
                raise TimeoutError(phase + ': ' + state.status + '; ' + state.debug_status)
            if window.live_actions or state.busy:
                return
            # The live worker publishes independently of Qt's display timer.
            # Wait for this snapshot to reach the widgets before inspecting them.
            if values and window.debug.seen != state.debug_serial:
                return
            if phase == 'ready' and state.ready and values:
                assert 'camera' in values, values.get('_camera')
                checks.append('automatic camera/debug/speed snapshot after map load')
                window.choose_camera('FREE_CAMERA')
                phase, deadline = 'free', time.monotonic() + 30
            elif phase == 'free' and values.get('camera') == 'FREE_CAMERA':
                assert all(c.currentData() == 'FREE_CAMERA' for c in window.camera_widgets)
                future = remote_mantini.control(window.live.session, 'PLAYER_CAMERA')
                phase = 'external_camera'
            elif phase == 'external_camera' and future.done() and values.get('camera') == 'PLAYER_CAMERA':
                future.result()
                checks.append('free/player camera readback, including change outside Mantini UI')
                future = window.live.session.submit('(set debug_objects TRUE)')
                serial = state.debug_serial
                phase = 'external_debug'
            elif phase == 'external_debug' and future.done() and state.debug_serial > serial and values.get('debug_objects'):
                future.result()
                assert all(w.isChecked() for w in window.debug_widgets['objects'])
                local_bounds = not values['debug_bounds']
                window.debug_change('bounds', local_bounds)
                serial = state.debug_serial
                phase = 'dirty'
            elif phase == 'dirty' and state.debug_serial > serial:
                assert window.debug.values['debug_bounds'] == local_bounds
                assert 'debug_bounds' in window.debug.dirty
                window.debug.refresh()
                phase = 'forced'
            elif phase == 'forced' and not window.debug.dirty:
                assert window.debug.values['debug_bounds'] == values['debug_bounds']
                checks.append('external debug flag readback; local edits preserved; explicit refresh replaces edits')
                window.create_preview()
                phase, deadline = 'preview', time.monotonic() + 45
            elif phase == 'preview' and state.preview:
                assert window.debug.names
                window.choose_camera('FOLLOW')
                phase = 'follow'
            elif phase == 'follow' and values.get('camera') == 'FOLLOW':
                checks.append('preview follow-camera readback')
                channel = next(name for name in window.debug.names if name)
                for name, value in [('animation_debug_enabled', True), ('animation_debug_view', '1'),
                                    ('blend_screen', channel), ('blend_horizontal', 0.0), ('blend_vertical', 0.0)]:
                    window.debug.edit(name, value)
                window.debug.apply_animation()
                phase = 'animation'
            elif phase == 'animation' and values.get('blend_screen') == channel and values.get('animation_debug_enabled') and values.get('animation_debug_view') == '1':
                pad = window.debug.pads[-1]
                parent = pad.parentWidget()
                while parent and not isinstance(parent, QScrollArea): parent = parent.parentWidget()
                if parent: parent.ensureWidgetVisible(pad)
                rect = pad.pad_rect()
                def event(kind, x, y, button, buttons):
                    point = QPointF(rect.left()+x*rect.width(), rect.top()+y*rect.height())
                    QApplication.sendEvent(pad, QMouseEvent(kind, point, pad.mapToGlobal(point), button, buttons, Qt.KeyboardModifier.NoModifier))
                event(QEvent.Type.MouseButtonPress, .5, .5, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
                for index in range(1, 101):
                    event(QEvent.Type.MouseMove, .5+.375*index/100, .5-.3*index/100, Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton)
                event(QEvent.Type.MouseButtonRelease, .875, .2, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
                assert abs(window.debug.values['blend_horizontal']-.75) < .001
                assert abs(window.debug.values['blend_vertical']+.6) < .001
                phase = 'dragged'
            elif phase == 'dragged' and abs(values.get('blend_horizontal', 10)-.75) < .001 and abs(values.get('blend_vertical', 10)+.6) < .001:
                assert 1 <= len(writes) <= 2, len(writes)
                checks.append('Qt drag: Bonobo axes/snapping; 100 moves coalesced; final game values read back')
                window.grab().save(str(report.parent / 'blend-light.png'))
                window.set_theme('dark')
                window.grab().save(str(report.parent / 'blend-dark.png'))
                # Use a valid game StringID that is absent from the loaded UI
                # options; Reach rejects invented string constants at compile.
                other_channel = next(name for name in window.debug.names if name and name != channel)
                window.debug.metadata(replace(window.character_info, blend_screens=(channel,)))
                future = window.live.session.submit(f'(set debug_animation_override_blend_channel_input {quote(other_channel)})')
                serial = state.debug_serial
                phase = 'unknown'
            elif phase == 'unknown' and future.done() and state.debug_serial > serial and values.get('_channel'):
                future.result()
                assert window.debug.values['blend_screen'] is None
                assert all(not pad.isEnabled() for pad in window.debug.pads)
                checks.append('unknown live blend channel reported without inventing a selection')
                finish({'ok': True, 'frozen': bool(getattr(sys, 'frozen', False)), 'pid': state.pid,
                        'blend_writes': len(writes), 'checks': checks})
        except Exception:
            if phase == 'closing':
                timer.stop(); report.write_text(json.dumps({'ok': False, 'error': traceback.format_exc()}, indent=2)); app.exit(1)
            else:
                finish({'ok': False, 'phase': phase, 'checks': checks, 'values': values, 'error': traceback.format_exc()})
    timer.timeout.connect(step)
    timer.start()
    window.launch_tool()
