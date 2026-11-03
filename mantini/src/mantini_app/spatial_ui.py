"""Bonobo-style screenshot calibration and interactive engine point picking."""
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import Qt, QRectF, QPointF, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPen, QPixmap, QColor
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QScrollArea, QSplitter, QVBoxLayout, QWidget)

from mantini_core import mantini_spatial as core
from .spatial import View, decode_image, placement
from .widgets import button, row


class ImageCanvas(QGraphicsView):
    clicked = Signal(object)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setMinimumSize(360, 300)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.anchors, self.selected, self.image_size = [], None, (0, 0)
        self.panning = None
        self.auto_fit = True
        self.setToolTip('Left-click to pick a point or mark the selected anchor. Wheel zooms; middle-drag pans. Fit restores the full screenshot. Coordinates use the original image pixels.')

    def load(self, image):
        self.scene().clear()
        self.image_size = image.width(), image.height()
        self.scene().addPixmap(QPixmap.fromImage(image))
        self.scene().setSceneRect(QRectF(0, 0, *self.image_size))
        self.selected = None
        self.fit()

    def fit(self):
        self.auto_fit = True
        if all(self.image_size):
            self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.auto_fit:
            self.fit()

    def wheelEvent(self, event):
        if not all(self.image_size):
            return
        factor = 1.2 if event.angleDelta().y() > 0 else 1/1.2
        zoom = self.transform().m11()*factor
        if .01 <= zoom <= 20:
            self.auto_fit = False
            self.scale(factor, factor)
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self.panning = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() == Qt.MouseButton.LeftButton and all(self.image_size):
            point = self.mapToScene(event.position().toPoint())
            if self.sceneRect().contains(point):
                self.clicked.emit((point.x()/self.image_size[0], point.y()/self.image_size[1]))
        event.accept()

    def mouseMoveEvent(self, event):
        if self.panning is not None:
            delta = event.position()-self.panning
            self.panning = event.position()
            self.auto_fit = False
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value()-round(delta.x()))
            self.verticalScrollBar().setValue(self.verticalScrollBar().value()-round(delta.y()))
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self.panning = None
            self.unsetCursor()
        event.accept()

    def drawForeground(self, painter, rect):
        if not all(self.image_size):
            return
        # Draw labels in viewport pixels so zooming never makes them unreadable.
        painter.save()
        painter.resetTransform()
        marks = [(a['screen'], 'ABCD'[i], QColor('#ffcf48')) for i, a in enumerate(self.anchors) if a['placed']]
        if self.selected is not None:
            marks.append((self.selected, '+', QColor('#64efb1')))
        for uv, label, color in marks:
            point = self.mapFromScene(QPointF(uv[0]*self.image_size[0], uv[1]*self.image_size[1]))
            painter.setPen(QPen(Qt.GlobalColor.black, 4))
            painter.drawEllipse(point, 6, 6)
            painter.setPen(QPen(color, 2))
            painter.drawEllipse(point, 6, 6)
            painter.drawLine(point.x()-10, point.y(), point.x()+10, point.y())
            painter.drawLine(point.x(), point.y()-10, point.x(), point.y()+10)
            painter.fillRect(QRectF(point.x()+9, point.y()-20, 20, 19), QColor(0, 0, 0, 190))
            painter.drawText(QRectF(point.x()+9, point.y()-20, 20, 19), Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()


class PointPicker(QDialog):
    def __init__(self, window, *, parent=None, project=None, scenario=None, reference=None, absolute=False, origin_offset=None):
        super().__init__(parent or window)
        self.window, self.project = window, project or window.project
        self.scenario = core.scenario_key(window.item.scenario if scenario is None else scenario)
        if self.project is None or not self.scenario:
            raise ValueError('Choose a project and scenario in Map Setup before opening the picker.')
        self.reference, self.absolute = reference, absolute
        self.offset = core.profiles(self.project.root).get(self.scenario, (0, 0)) if origin_offset is None else core.xy(origin_offset)
        self.key = '\n'.join((str(Path(self.project.root).resolve()).casefold(), self.project.game,
            str(self.project.tags_root).casefold(), self.scenario))
        cache = getattr(window, '_spatial_views', None)
        if cache is None:
            window._spatial_views = cache = {}
        self.view = deepcopy(cache.get(self.key, View()))
        self.pending = None
        self.result_point = self.hit = None
        self.stamp = None
        self.closed = False
        self.rendering = False
        self.setWindowTitle('Mantini — Screenshot & 3D Points')
        self.resize(1180, 780)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.capture_button = button('Capture + Camera', self.capture, 'Capture TagTest’s rendered view and its camera. Use Free Camera and let it settle before capturing. Captures remain in the kit’s screenshots folder. Requires this scenario loaded in Mantini’s Reach TagTest.')
        self.open_button = button('Open Image…', self.open_image, 'Load a screenshot for four-anchor calibration. Replacing the image resets anchors and camera metadata.')
        top.addWidget(self.capture_button)
        top.addWidget(self.open_button)
        top.addWidget(button('Fit', lambda: self.canvas.fit(), 'Fit the entire screenshot in the viewer.'))
        self.map_label = QLabel(Path(self.scenario).name)
        self.map_label.setToolTip(self.scenario + '\nPicking changes the draft only. Create / Respawn or Run Tasks to use it.')
        top.addWidget(self.map_label, 1)
        layout.addLayout(top)
        split = QSplitter()
        self.canvas = ImageCanvas()
        self.canvas.clicked.connect(self.click_image)
        split.addWidget(self.canvas)
        self.controls = QWidget()
        form = QFormLayout(self.controls)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.saved = QComboBox()
        self.saved.setMinimumContentsLength(12)
        self.saved.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.saved.setToolTip('Saved screenshots and calibrations for this project and scenario, shared with Foundry.')
        form.addRow('Saved View:', self.saved)
        form.addRow(row(button('Load', self.load_profile, 'Load the selected profile, verify its screenshot fingerprint and restore camera/anchors.'),
                        button('Refresh', self.profiles, 'Refresh the saved views for this scenario.')))
        self.name = QLineEdit()
        self.name.setMaxLength(128)
        self.name.setToolTip('Name for this saved screenshot and calibration. Save Copy creates a separate profile.')
        self.name.textEdited.connect(self.rename)
        form.addRow('Name:', self.name)
        form.addRow(row(button('Save View', self.save_profile, 'Save this profile and an immutable copy of its screenshot in user/all/mantini/foundry/calibrations.'),
                        button('Save Copy', lambda: self.save_profile(copy=True), 'Save this screenshot/calibration as a separate profile.')))
        self.mode = QComboBox()
        for label, key in (('Four Anchors', 'CALIBRATED'), ('Game Collision', 'ENGINE'), ('Height Plane', 'HEIGHT')):
            self.mode.addItem(label, key)
        self.mode.setToolTip('Four Anchors maps four known points on one horizontal plane. Game Collision casts into the loaded map without Blender geometry. Height Plane intersects the recorded camera ray with World Z. The latter two require Capture + Camera.')
        self.mode.currentIndexChanged.connect(self.changed)
        form.addRow('Placement:', self.mode)
        self.height = self.number('Absolute game Z for the calibrated surface or height plane. This is not affected by Map Origin XY.')
        form.addRow('World Z:', self.height)
        self.distance = self.number('Maximum collision ray length in game units. A miss keeps Use Point disabled.', .1, 10000)
        form.addRow('Ray Distance:', self.distance)
        self.anchor_body = QWidget()
        anchors = QFormLayout(self.anchor_body)
        anchors.setContentsMargins(0, 0, 0, 0)
        self.anchor_spins = []
        for index, label in enumerate('ABCD'):
            x, y = self.number('Absolute world X for anchor ' + label), self.number('Absolute world Y for anchor ' + label)
            self.anchor_spins.append((x, y))
            anchors.addRow(label + ' XY:', row(x, y))
        form.addRow(self.anchor_body)
        self.click_action = QComboBox()
        self.click_action.addItem('Pick Point', -1)
        for i, label in enumerate('ABCD'):
            self.click_action.addItem('Mark Anchor ' + label, i)
        self.click_action.setToolTip('Mark each anchor at the screenshot location matching its absolute world XY. All four anchors must share World Z and surround the usable area. Then choose Pick Point. Picks outside the anchors are rejected.')
        form.addRow('Click Action:', self.click_action)
        self.known = QComboBox()
        self.known.addItem('Choose a known point…', None)
        if core.scenario_key(window.item.scenario) == self.scenario:
            for point in window.item.points:
                if point.ready and not point.from_camera and not point.use_scenario and point.space == 'WORLD' and point.use_xyz:
                    self.known.addItem(point.name, (point.x+self.offset[0], point.y+self.offset[1], point.z))
        self.known.setMinimumContentsLength(12)
        self.known.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.known.setToolTip('Use a confirmed exact world-space task point as the selected anchor’s coordinates. Map Origin XY is included.')
        form.addRow(self.known)
        self.known_button = button('Use for Anchor', self.known_anchor, 'Copy the known point’s absolute XY and Z to the selected anchor. Other placed anchors must share that Z.')
        form.addRow(self.known_button)
        self.result_label = QLabel('No point selected')
        self.result_label.setWordWrap(True)
        self.result_label.setToolTip('World XYZ is the collision or calibrated result. Relative picks capture the live parent frame; manual world points subtract Map Origin XY exactly once.')
        form.addRow(self.result_label)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(self.controls)
        split.addWidget(area)
        split.setSizes([820, 320])
        layout.addWidget(split, 1)
        self.status = QLabel('Capture a view or open a saved screenshot.')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.use = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.use.setText('Use Point')
        self.use.setToolTip('Copy this exact position into the open editor. This neither moves actors nor saves a scenario.')
        self.buttons.accepted.connect(self.accept_point)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.render()
        self.profiles()
        if self.view.path:
            self.work(lambda: decode_image(self.view.path), self.restore_image)
        else:
            identifier = window.settings.values.get('calibration_profiles', {}).get(self.key)
            if identifier:
                self.load_profile(identifier=identifier, discard=False)
        self.tick()

    def number(self, tooltip, low=-100000, high=100000):
        spin = QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(5)
        spin.setToolTip(tooltip)
        spin.valueChanged.connect(self.changed)
        return spin

    def say(self, text):
        self.status.setText(str(text))
        self.status.setToolTip(str(text))

    def work(self, function, callback):
        if self.pending or self.closed:
            return
        self.pending = ('background', callback)
        self.say('Working…')
        def finish(value, error):
            if self.closed:
                return
            self.pending = None
            try:
                if error:
                    raise error
                callback(value)
            except Exception as exc:
                self.say(exc)
            self.tick()
        self.window.work.submit(function, finish)
        self.tick()

    def live(self, action, callback, **kwargs):
        if self.pending:
            return
        self.pending = (self.window.live.submit(action, self.project, self.scenario, **kwargs), callback)
        self.say('Capturing…' if action == 'capture_spatial' else 'Picking…')
        self.tick()

    def render(self):
        self.rendering = True
        self.name.setText(self.view.name)
        self.mode.setCurrentIndex(self.mode.findData(self.view.mode))
        self.height.setValue(self.view.height)
        self.distance.setValue(self.view.distance)
        for anchor, spins in zip(self.view.anchors, self.anchor_spins):
            for spin, value in zip(spins, anchor['world']):
                spin.setValue(value)
        self.canvas.anchors = self.view.anchors
        self.canvas.viewport().update()
        self.rendering = False
        self.mode_controls()

    def mode_controls(self):
        calibrated = self.view.mode == 'CALIBRATED'
        self.anchor_body.setVisible(calibrated)
        self.known.setVisible(calibrated)
        self.known_button.setVisible(calibrated)
        self.click_action.setEnabled(calibrated)
        if not calibrated:
            self.click_action.setCurrentIndex(0)
        self.height.setEnabled(self.view.mode in {'CALIBRATED', 'HEIGHT'})
        self.distance.setEnabled(self.view.mode == 'ENGINE')

    def changed(self, *_):
        if self.rendering:
            return
        self.view.name = self.name.text()
        self.view.mode = self.mode.currentData() or ''
        self.view.height, self.view.distance = self.height.value(), self.distance.value()
        for anchor, spins in zip(self.view.anchors, self.anchor_spins):
            anchor['world'] = [spin.value() for spin in spins]
        self.view.dirty = True
        self.clear_hit()
        self.mode_controls()

    def rename(self, text):
        self.view.name, self.view.dirty = text, True

    def clear_hit(self):
        self.hit = self.result_point = None
        self.canvas.selected = None
        self.result_label.setText('No point selected')
        self.use.setEnabled(False)
        self.canvas.viewport().update()

    def discard_view(self):
        return not self.view.dirty or QMessageBox.question(self, 'Replace calibration?',
            'Replace the unsaved screenshot/calibration in this view? Save View first to keep it.',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def restore_image(self, decoded):
        if decoded[1] != self.view.digest or (decoded[2].width(), decoded[2].height()) != self.view.size:
            self.view = View()
            self.render()
            raise ValueError('The screenshot changed. Open it again and recalibrate.')
        self.canvas.load(decoded[2])
        self.say('Screenshot ready.')

    def open_image(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Open Screenshot', str(Path(self.project.root)/'screenshots'),
            'Screenshots (*.png *.tif *.tiff *.jpg *.jpeg *.bmp)')
        if path and self.discard_view():
            self.work(lambda: decode_image(path), self.set_image)

    def set_image(self, decoded, camera=None):
        self.view.image(decoded, camera)
        self.clear_hit()
        self.stamp = None
        self.canvas.load(decoded[2])
        self.render()
        self.say('Screenshot ready. Choose anchors or click a surface.')

    def capture(self):
        if not self.discard_view():
            return
        def captured(value):
            def decoded(image):
                self.set_image(image, value['camera'])
                self.stamp = value['stamp']
                if value['warning']:
                    self.say(value['warning'])
            self.work(lambda: decode_image(value['path']), decoded)
        self.live('capture_spatial', captured)

    def profiles(self):
        selected = self.saved.currentData() or self.view.identifier
        self.saved.clear()
        try:
            for identifier, name in core.list_calibrations(self.project.root, self.scenario):
                self.saved.addItem(name, identifier)
            self.saved.setCurrentIndex(max(0, self.saved.findData(selected)))
        except Exception as exc:
            self.say(exc)

    def remember(self):
        self.window.settings.values.setdefault('calibration_profiles', {})[self.key] = self.view.identifier

    def load_profile(self, *, identifier=None, discard=True):
        identifier = identifier or self.saved.currentData()
        if not identifier or discard and not self.discard_view():
            return
        def loaded(value):
            self.view, image = value
            self.stamp = None
            self.clear_hit()
            self.canvas.load(image)
            self.render()
            self.remember()
            self.say('Saved view loaded.' if self.view.mode != 'SURFACE' else 'This view used Blender geometry. Choose Game Collision or Height Plane here.')
        self.work(lambda: View.load(self.project, self.scenario, identifier), loaded)

    def save_profile(self, *, copy=False):
        self.window.flush_editor()
        view = deepcopy(self.view)
        def saved(identifier):
            self.view.identifier, self.view.dirty = identifier, False
            self.remember()
            self.profiles()
            self.saved.setCurrentIndex(self.saved.findData(identifier))
            self.say('View and screenshot saved.')
        self.work(lambda: view.save(self.project, self.scenario, copy=copy), saved)

    def known_anchor(self):
        index, point = self.click_action.currentData(), self.known.currentData()
        try:
            if index is None or index < 0 or point is None:
                raise ValueError('Choose Mark Anchor A–D and a known point first.')
            if any(a['placed'] for i, a in enumerate(self.view.anchors) if i != index) and abs(point[2]-self.view.height) > .001:
                raise ValueError('All calibration anchors must share World Z.')
            self.height.setValue(point[2])
            for spin, value in zip(self.anchor_spins[index], point[:2]):
                spin.setValue(value)
            self.say('Coordinates copied. Mark the matching image location.')
        except Exception as exc:
            self.say(exc)

    def click_image(self, uv):
        if self.pending or not self.view.path:
            return
        self.clear_hit()
        try:
            index = self.click_action.currentData()
            if self.view.mode == 'CALIBRATED' and index >= 0:
                self.view.anchors[index].update(screen=list(uv), placed=True)
                self.view.dirty = True
                self.canvas.viewport().update()
                self.say('Anchor ' + 'ABCD'[index] + ' marked. Enter its absolute world XY.')
                return
            request = self.view.pick(uv)
            def picked(value):
                if value['world'] is None:
                    self.say('No collision hit. Try another surface or increase Ray Distance.')
                    return
                self.hit = value
                self.stamp = value.get('stamp', self.stamp)
                self.canvas.selected = uv
                self.canvas.viewport().update()
                xyz = value['world']
                self.result_label.setText('World XYZ: ' + ', '.join(f'{v:.5f}' for v in xyz))
                self.say('Point selected. Use Point copies it into the draft.')
            if 'ray' in request or self.reference is not None:
                self.live('pick_spatial', picked, **request, distance=self.view.distance,
                    reference=self.reference, expected=self.stamp)
            else:
                picked(request)
            self.tick()
        except Exception as exc:
            self.say(exc)

    def valid_hit(self):
        if self.hit is None:
            return False
        stamp = self.hit.get('stamp')
        if stamp:
            state = self.window.live.state
            return (state.ready and state.connection == 'connected' and
                    (state.pid, state.debug_epoch) == stamp[:2] and core.scenario_key(state.map_name) == self.scenario)
        return True

    def tick(self):
        if self.closed:
            return
        if self.pending and self.pending[0] != 'background' and self.pending[0].done():
            future, callback = self.pending
            self.pending = None
            try:
                callback(future.result())
            except Exception as exc:
                self.say(exc)
        idle = not self.pending
        state = self.window.live.state
        self.controls.setEnabled(idle)
        self.canvas.setEnabled(idle)
        self.open_button.setEnabled(idle)
        self.capture_button.setEnabled(self.window.project is not None and self.window.project.game == 'reach' and idle and state.playback and state.ready and not state.busy and not self.window.live_actions and
            self.project == self.window.live.project and core.scenario_key(state.map_name) == self.scenario)
        if self.stamp and (state.connection != 'connected' or (state.pid, state.debug_epoch) != self.stamp[:2]):
            self.stamp = None
            if self.hit is not None and self.hit.get('stamp'):
                self.clear_hit()
                self.say('Game connection or map changed. Capture or pick again.')
        if self.hit is not None and not self.valid_hit():
            self.clear_hit()
            self.say('Game connection or map changed. Capture or pick again.')
            self.stamp = None
        self.use.setEnabled(idle and self.valid_hit())

    def accept_point(self):
        if self.pending or not self.valid_hit():
            return
        try:
            self.result_point = placement(self.hit, self.offset, absolute=self.absolute)
            self.accept()
        except Exception as exc:
            self.say(exc)

    def done(self, result):
        self.closed = True
        self.timer.stop()
        self.window._spatial_views[self.key] = deepcopy(self.view)
        if self.pending and self.pending[0] != 'background':
            self.pending[0].cancel()
        super().done(result)


def pick_point(window, **kwargs):
    dialog = PointPicker(window, **kwargs)
    return dialog.result_point if dialog.exec() else None
