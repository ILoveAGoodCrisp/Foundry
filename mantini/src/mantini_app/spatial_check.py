"""Opt-in captured-image -> engine collision -> exact preview placement check."""
from dataclasses import replace
import json
import sys
import time
import traceback

from PySide6.QtCore import QEvent, QPointF, QTimer, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication
from foundry_runtime import remote_camera
from mantini_core import mantini_spatial as core, mantini_spatial_native as native
from .spatial_ui import PointPicker


def run(app, window, report):
    report.parent.mkdir(parents=True, exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    errors, checks = [], []
    window.error = lambda error: errors.append(str(error))
    window.setup.update(character='objects/characters/marine/ai/trooper.character', weapon='', variant='',
        team='human', weapon_up=True, origin={'x':0., 'y':0.})
    window.item = replace(window.item, main_count=1)
    window.render()
    phase, deadline = 'ready', time.monotonic()+170
    future = picker = selected = outcome = None
    settle_until = 0
    timer = QTimer(window)
    timer.setInterval(100)

    def finish(result):
        nonlocal phase, deadline, outcome
        outcome, phase, deadline = result, 'closing', time.monotonic()+30
        if picker is not None and not picker.closed:
            picker.reject()
        window.live_action('close_tool')

    def step():
        nonlocal phase, deadline, future, picker, selected, settle_until
        try:
            state = window.live.state
            if phase == 'closing':
                if not window.live_actions:
                    timer.stop(); report.write_text(json.dumps(outcome,indent=2)+'\n')
                    window.undo.clear(); window.close()
                    def closed():
                        if window.isVisible(): QTimer.singleShot(50, closed)
                        else: app.exit(0 if outcome['ok'] else 1)
                    closed()
                elif time.monotonic()>deadline: raise TimeoutError('Closing TagTest timed out')
                return
            if errors or state.error:
                raise RuntimeError('; '.join(errors) or state.error)
            if time.monotonic()>deadline:
                raise TimeoutError(phase+': '+(picker.status.text() if picker else state.status))
            if window.live_actions or state.busy:
                return
            if phase == 'ready' and state.ready:
                window.choose_camera('FREE_CAMERA')
                phase, deadline = 'free', time.monotonic()+90
            elif phase == 'free':
                future = remote_camera.write(window.live.session, '2 2 10 0 0 -1 1 0 0 1.1')
                phase = 'camera'
            elif phase == 'camera' and future.done():
                future.result()
                settle_until = time.monotonic()+2
                phase = 'settle'
            elif phase == 'settle' and time.monotonic() >= settle_until:
                picker = PointPicker(window)
                picker.show()
                picker.capture()
                phase = 'capture'
            elif phase == 'capture' and not picker.pending:
                assert picker.view.camera, picker.status.text()
                assert picker.view.mode == 'ENGINE'
                assert all(picker.canvas.image_size)
                checks.append('native screenshot decoded with matching before/after camera and map')
                position = QPointF(picker.canvas.mapFromScene(QPointF(picker.view.size[0]/2,picker.view.size[1]/2)))
                QApplication.sendEvent(picker.canvas.viewport(), QMouseEvent(QEvent.Type.MouseButtonPress, position,
                    picker.canvas.viewport().mapToGlobal(position), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
                phase = 'collision'
            elif phase == 'collision' and not picker.pending:
                assert picker.hit is not None, picker.status.text()
                world = picker.hit['world']
                assert abs(world[0]-2)<.1 and abs(world[1]-2)<.1, world
                assert world[2]<9, world
                ray = core.camera_ray(picker.view.camera,picker.view.size,picker.canvas.selected)
                plane = core.plane_hit(*ray,world[2])
                assert max(abs(a-b) for a,b in zip(plane,world)) < .001
                picker.grab().save(str(report.parent/'collision-light.png'))
                window.set_theme('dark')
                picker.grab().save(str(report.parent/'collision-dark.png'))
                checks.append('real Qt image click and engine collision; camera ray agrees with height plane')
                picker.accept_point()
                selected = picker.result_point
                assert selected is not None
                window.setup['origin'] = dict(x=selected[0],y=selected[1],z=selected[2],use_xyz=True)
                window.create_preview()
                phase, deadline = 'spawn', time.monotonic()+45
            elif phase == 'spawn' and state.preview:
                session = window.live.session
                handle = session._mantini_state.rig.actor_handle
                future = session._submit_operation(lambda client,end: native.object_pose(session,client,end,handle),5)
                phase = 'pose'
            elif phase == 'pose' and future.done():
                position = future.result()[0]
                offset = core.profiles(window.project.root).get(core.scenario_key(window.item.scenario),(0,0))
                expected = selected[0]+offset[0],selected[1]+offset[1],selected[2]
                assert max(abs(a-b) for a,b in zip(position,expected))<.15, (position,expected)
                checks.append('picked XYZ creates the User Squad at the selected collision position')
                finish(dict(ok=True,frozen=bool(getattr(sys,'frozen',False)),checks=checks,position=position))
        except Exception:
            if phase == 'closing':
                timer.stop(); report.write_text(json.dumps(dict(ok=False,error=traceback.format_exc()),indent=2)); app.exit(1)
            else:
                finish(dict(ok=False,phase=phase,checks=checks,error=traceback.format_exc()))
    timer.timeout.connect(step)
    timer.start()
    window.launch_tool()
