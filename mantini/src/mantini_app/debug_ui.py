"""Live setting drafts and Bonobo's bounded, coalesced two-axis blend input."""
import time

from PySide6.QtCore import Qt, QPointF, QRectF, Signal
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
    QFormLayout, QLabel, QToolButton, QVBoxLayout, QWidget)

from mantini_core import mantini_live, remote_mantini
from .widgets import button, row


ANIMATION = ('animation_debug_enabled', 'animation_debug_view', 'blend_screen', 'blend_horizontal', 'blend_vertical')
BLEND = ('blend_screen', 'blend_horizontal', 'blend_vertical')


def focused(widget):
    focus = QApplication.focusWidget()
    return widget.hasFocus() or focus is not None and widget.isAncestorOf(focus)


def blocked(widget, method, value):
    old = widget.blockSignals(True)
    try:
        getattr(widget, method)(value)
    finally:
        widget.blockSignals(old)


class BlendPad(QWidget):
    pointChanged = Signal(float, float)
    draggingChanged = Signal(bool)

    def __init__(self):
        super().__init__()
        self.horizontal = self.vertical = 0.0
        self.dragging = False
        self.setMinimumSize(150, 160)
        self.setMaximumHeight(220)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip('Drag to apply the selected blend screen live. Left/right is -1/+1; top/bottom is -1/+1, matching Bonobo. Values use hundredths and snap within 0.03 of a tenth. Release or Esc keeps the applied value; Center sends zero.')

    def pad_rect(self):
        size = max(1, min(self.width() - 36, self.height() - 30))
        return QRectF((self.width() - size) / 2, 8, size, size)

    def set_point(self, horizontal, vertical):
        self.horizontal, self.vertical = horizontal, vertical
        self.update()

    def place(self, position):
        rect = self.pad_rect()
        # Core geometry uses bottom-up coordinates; Qt's origin is top-left.
        x, y = mantini_live.blend_point((rect.left(), 0, rect.width()), position.x(), rect.bottom() - position.y())
        self.set_point(x, y)
        self.pointChanged.emit(x, y)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.pad_rect().contains(event.position()):
            self.setFocus()
            self.dragging = True
            self.draggingChanged.emit(True)
            self.place(event.position())
            event.accept()

    def mouseMoveEvent(self, event):
        if self.dragging:
            self.place(event.position())
            event.accept()

    def mouseReleaseEvent(self, event):
        if self.dragging and event.button() == Qt.MouseButton.LeftButton:
            self.place(event.position())
            self.stop_drag()
            event.accept()

    def stop_drag(self):
        if self.dragging:
            self.dragging = False
            self.draggingChanged.emit(False)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.stop_drag()
            event.accept()
        else:
            super().keyPressEvent(event)

    def changeEvent(self, event):
        if event.type() == event.Type.EnabledChange and not self.isEnabled():
            self.stop_drag()
        super().changeEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect, palette = self.pad_rect(), self.palette()
        painter.fillRect(rect, palette.base())
        painter.setPen(QPen(palette.mid().color(), 1))
        painter.drawRect(rect)
        for fraction in (.25, .5, .75):
            painter.setPen(QPen(palette.mid().color(), 1, Qt.PenStyle.SolidLine if fraction == .5 else Qt.PenStyle.DotLine))
            x, y = rect.left() + rect.width()*fraction, rect.top() + rect.height()*fraction
            painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
        painter.setPen(palette.text().color())
        painter.drawText(QRectF(0, rect.top(), rect.left()-3, 20), Qt.AlignmentFlag.AlignRight, '-1')
        painter.drawText(QRectF(0, rect.bottom()-20, rect.left()-3, 20), Qt.AlignmentFlag.AlignRight, '+1')
        painter.drawText(QRectF(rect.left(), rect.bottom()+2, rect.width(), 18), Qt.AlignmentFlag.AlignLeft, '-1')
        painter.drawText(QRectF(rect.left(), rect.bottom()+2, rect.width(), 18), Qt.AlignmentFlag.AlignRight, '+1')
        x = rect.left() + (self.horizontal+1)*rect.width()/2
        y = rect.top() + (self.vertical+1)*rect.height()/2
        color = palette.highlight().color() if self.isEnabled() else palette.mid().color()
        painter.setPen(QPen(color, 2))
        painter.drawLine(QPointF(x-8, y), QPointF(x+8, y))
        painter.drawLine(QPointF(x, y-8), QPointF(x, y+8))
        painter.drawEllipse(QPointF(x, y), 4, 4)


class DebugState:
    def __init__(self, window):
        self.window = window
        self.values = {**{'debug_' + key: False for key in remote_mantini.DEBUG_FLAGS},
            'motion_blur': True, 'debug_character_only': False, 'camera': window.camera_choice,
            'animation_debug_enabled': False, 'animation_debug_view': '0', 'blend_screen': '',
            'blend_horizontal': 0.0, 'blend_vertical': 0.0}
        self.dirty, self.versions, self.fences = set(), {}, {}
        self.widgets = {}
        self.names = ()
        self.auto = bool(window.settings.values.get('auto_debug', True))
        self.expanded = bool(window.settings.values.get('animation_debug_expanded', False))
        self.panels, self.pads, self.statuses, self.auto_widgets, self.refresh_buttons = [], [], [], [], []
        self.identity = None
        self.seen = -1
        self.notes = ''
        self._pending_blend = self._blend_future = self._last_blend = None
        self._next_blend = 0

    def register(self, name, widget):
        self.widgets.setdefault(name, []).append(widget)
        return widget

    def options(self):
        return tuple(dict.fromkeys((self.values.get('blend_screen') or '', *self.names)))

    def configure(self):
        if not self.window._closing:
            self.window.live.submit('debug_options', self.auto, self.options())

    def edit(self, name, value):
        if self.values.get(name) == value:
            return
        self.values[name] = value
        self.versions[name] = self.versions.get(name, 0) + 1
        self.dirty.add(name)
        if name == 'blend_screen':
            self.cancel_drag()
            self.configure()
        self.render()

    def applied(self, versions, identity):
        state = self.window.live.state
        if identity != (state.pid, state.debug_epoch):
            return
        for name, version in versions.items():
            if self.versions.get(name, 0) == version:
                self.dirty.discard(name)
                # Do not consume an older snapshot arriving with the write reply.
                self.fences[name] = state.debug_serial

    def send(self, action, fields, **kwargs):
        versions = {name: self.versions.get(name, 0) for name in fields}
        state = self.window.live.state
        identity = state.pid, state.debug_epoch
        self.window.live_action('control', action, callback=lambda _: self.applied(versions, identity), **kwargs)

    def apply_debug(self):
        self.window.flush_editor()
        flags = {key: self.values['debug_' + key] for key in remote_mantini.DEBUG_FLAGS}
        flags['motion_blur'] = self.values['motion_blur']
        self.send('DEBUG', (*('debug_' + k for k in remote_mantini.DEBUG_FLAGS), 'motion_blur', 'debug_character_only'),
            flags=flags, preview_only=self.values['debug_character_only'])

    def camera(self, value):
        if value not in {'FREE_CAMERA', 'PLAYER_CAMERA', 'FOLLOW'}:
            return
        self.edit('camera', value)
        self.send(value, ('camera',))

    def apply_animation(self):
        self.window.flush_editor()
        self.cancel_drag()
        self.send('ANIMATION_DEBUG', ANIMATION, animation_debug=dict(
            enabled=self.values['animation_debug_enabled'], view=int(self.values['animation_debug_view']),
            blend=self.values['blend_screen'] or '', horizontal=self.values['blend_horizontal'], vertical=self.values['blend_vertical']))

    def refresh(self):
        versions = dict(self.versions)
        self.cancel_drag()
        def finish(values):
            values = dict(values)
            values.setdefault('camera', '')
            if '_channel' in values:
                values['blend_screen'] = None
            for name, value in values.items():
                if name in self.values and self.versions.get(name, 0) == versions.get(name, 0):
                    self.dirty.discard(name)
                    self.fences.pop(name, None)
                    self.values[name] = value
            if '_channel' in values and self.versions.get('blend_screen', 0) == versions.get('blend_screen', 0):
                self.values['blend_screen'] = None
                self.dirty.discard('blend_screen')
            self.render()
        self.window.live_action('refresh_debug', self.options(), callback=finish)

    def readback_controls(self):
        auto = QCheckBox('Auto Refresh')
        auto.setChecked(self.auto)
        auto.setToolTip('Read camera, speed, debug flags and blend values about every three seconds. Unapplied edits are preserved; reads wait behind active actor operations.')
        auto.toggled.connect(self.set_auto)
        self.auto_widgets.append(auto)
        refresh = self.window.live_button('Refresh From Tool', self.refresh, 'Read the actual game settings and replace unapplied choices. This sends no setting changes.', 'readback')
        self.refresh_buttons.append(refresh)
        status = QLabel('Live settings: offline')
        status.setWordWrap(True)
        self.statuses.append(status)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(row(auto, refresh))
        layout.addWidget(status)
        return body

    def set_auto(self, value):
        self.auto = value
        for widget in self.auto_widgets:
            blocked(widget, 'setChecked', value)
        self.configure()

    def animation_controls(self):
        outer = QWidget()
        layout = QVBoxLayout(outer)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QToolButton()
        header.setText('Animation / Blend')
        header.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        header.setCheckable(True)
        header.setToolTip('Expand animation diagnostics and Bonobo’s live blend-screen pad.')
        layout.addWidget(header)
        body = QWidget()
        form = QFormLayout(body)
        form.setContentsMargins(0, 4, 0, 0)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        enabled = self.register('animation_debug_enabled', QCheckBox('Animation Debug View'))
        enabled.setToolTip('Enable animation diagnostics when Apply Animation Debug is pressed.')
        enabled.clicked.connect(lambda value: self.edit('animation_debug_enabled', value))
        form.addRow(enabled)
        view = self.register('animation_debug_view', QComboBox())
        view.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        view.setMinimumContentsLength(9)
        for index, label in enumerate(('Standard', 'Interpolation', 'First Person Primary', 'First Person Secondary', 'Ranged Action')):
            view.addItem(label, str(index))
        view.setToolTip('Animation diagnostic view to apply. Readback displays the current engine selection.')
        view.activated.connect(lambda _: self.edit('animation_debug_view', view.currentData()))
        form.addRow('View:', view)
        channel = self.register('blend_screen', QComboBox())
        channel.setEditable(True)
        channel.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        channel.setMinimumContentsLength(9)
        channel.addItem('None', '')
        channel.setToolTip('Blend screen from the refreshed character graph, or a typed channel name. None clears the override when Apply Animation Debug is pressed. Dragging applies the selected channel immediately.')
        channel.activated.connect(lambda _: self.edit('blend_screen', channel.currentData() if channel.currentData() is not None else channel.currentText()))
        channel.lineEdit().editingFinished.connect(lambda: self.edit('blend_screen', channel.currentText().strip()) if channel.lineEdit().isModified() else None)
        form.addRow('Blend Screen:', channel)
        for name, label in (('blend_horizontal', 'Horizontal:'), ('blend_vertical', 'Vertical:')):
            spin = self.register(name, QDoubleSpinBox())
            spin.setRange(-1, 1)
            spin.setDecimals(2)
            spin.setSingleStep(.01)
            spin.setToolTip('Blend input between -1 and 1. Apply Animation Debug sends typed values; the pad applies them while dragging.')
            spin.editingFinished.connect(lambda s=spin, n=name: self.edit(n, s.value()))
            form.addRow(label, spin)
        pad = BlendPad()
        pad.pointChanged.connect(self.drag_point)
        pad.draggingChanged.connect(self.dragging)
        self.pads.append(pad)
        form.addRow(pad)
        form.addRow(self.window.live_button('Center Blend', lambda: self.drag_point(0, 0), 'Apply zero horizontal and vertical input to the selected channel.', 'blend'))
        form.addRow(self.window.live_button('Apply Animation Debug', self.apply_animation, 'Apply animation diagnostics, view, channel and numeric inputs. Selecting None disables the blend override.', 'control'))
        layout.addWidget(body)
        self.panels.append((header, body))
        header.toggled.connect(self.expand)
        self.expand(self.expanded)
        return outer

    def expand(self, value):
        self.expanded = value
        for header, body in self.panels:
            blocked(header, 'setChecked', value)
            header.setArrowType(Qt.ArrowType.DownArrow if value else Qt.ArrowType.RightArrow)
            body.setVisible(value)
        if not value:
            for pad in self.pads:
                pad.stop_drag()

    def metadata(self, info=None):
        self.names = tuple(info.blend_screens) if info else ()
        for widget in self.widgets.get('blend_screen', ()):
            old = widget.blockSignals(True)
            widget.clear()
            widget.addItem('None', '')
            for name in dict.fromkeys(self.names):
                if name:
                    widget.addItem(name, name)
            widget.blockSignals(old)
        self.configure()
        self.render()

    def render(self):
        for key, widgets in self.window.debug_widgets.items():
            name = key if key == 'motion_blur' else 'debug_' + key
            for widget in widgets:
                blocked(widget, 'setChecked', bool(self.values.get(name, False)))
        for camera in self.window.camera_widgets:
            if not camera.view().isVisible():
                blocked(camera, 'setCurrentIndex', max(0, camera.findData(self.values.get('camera', ''))))
        for name, widgets in self.widgets.items():
            value = self.values[name]
            for widget in widgets:
                if isinstance(widget, QComboBox) and not widget.isEditable():
                    if widget.view().isVisible():
                        continue
                elif not isinstance(widget, QCheckBox) and focused(widget):
                    continue
                if isinstance(widget, QCheckBox):
                    blocked(widget, 'setChecked', value)
                elif isinstance(widget, QDoubleSpinBox):
                    blocked(widget, 'setValue', value)
                elif name == 'blend_screen':
                    index = widget.findData(value) if value is not None else -1
                    blocked(widget, 'setCurrentIndex', index)
                    if index < 0:
                        blocked(widget, 'setEditText', value or '')
                        widget.lineEdit().setPlaceholderText('Unknown live channel' if value is None else 'Channel name')
                else:
                    blocked(widget, 'setCurrentIndex', widget.findData(value))
        for pad in self.pads:
            pad.set_point(self.values['blend_horizontal'], self.values['blend_vertical'])

    def dragging(self, active):
        if active:
            self._last_blend = None

    def drag_point(self, horizontal, vertical):
        channel = self.values['blend_screen']
        if not channel:
            return
        self.edit('blend_horizontal', horizontal)
        self.edit('blend_vertical', vertical)
        state = self.window.live.state
        self._pending_blend = ((state.pid, state.debug_epoch), channel, horizontal, vertical)

    def cancel_drag(self):
        self._pending_blend = self._last_blend = None
        for pad in self.pads:
            pad.stop_drag()

    def tick(self, state):
        identity = state.pid, state.debug_epoch, state.connection
        if identity != self.identity:
            self.cancel_drag()
            self.identity, self.seen = identity, -1
            self.fences.clear()
        dragging = any(pad.dragging for pad in self.pads)
        if state.debug_values and state.connection == 'connected' and state.debug_serial != self.seen:
            self.seen = state.debug_serial
            values = dict(state.debug_values)
            self.notes = '\n'.join(values[key] for key in ('_camera', '_filter', '_channel') if values.get(key))
            if 'camera' not in values:
                values['camera'] = ''
            if '_channel' in values:
                values['blend_screen'] = None
            for name, value in values.items():
                if name in self.values and name not in self.dirty and state.debug_serial > self.fences.get(name, -1) and not (dragging and name in BLEND):
                    self.values[name] = value
            self.render()
        if self._blend_future and self._blend_future[0].done():
            future, versions, target = self._blend_future
            self._blend_future = None
            try:
                future.result()
                self.applied(versions, target)
            except Exception as exc:
                self.cancel_drag()
                self.notes = str(exc)
        live = self.window.project is not None and self.window.project.game == 'reach' and state.playback and state.ready and state.connection == 'connected' and not self.window._closing
        if self._pending_blend and not self._blend_future and time.monotonic() >= self._next_blend:
            point, self._pending_blend = self._pending_blend, None
            target, channel, horizontal, vertical = point
            if live and target == (state.pid, state.debug_epoch) and point != self._last_blend:
                versions = {name: self.versions.get(name, 0) for name in BLEND}
                future = self.window.live.submit('blend_input', channel, horizontal, vertical, target)
                self._blend_future = future, versions, target
                self._last_blend = point
                self._next_blend = time.monotonic() + .1
        for pad in self.pads:
            pad.setEnabled(live and bool(self.values['blend_screen']) and not self.window.live_actions and (not state.busy or self._blend_future is not None))
        if state.connection != 'connected':
            detail = 'Live settings: offline'
        elif state.debug_status.startswith('Readback unavailable:'):
            detail = 'Readback unavailable'
        elif not state.debug_values:
            detail = 'Waiting for settings…'
        else:
            detail = 'Live settings' if self.auto else 'Manual refresh'
        if self.dirty:
            detail += ' · Unapplied edits'
        for label in self.statuses:
            label.setText(detail)
            label.setToolTip('\n'.join(part for part in (state.debug_status, self.notes) if part) or detail)
        for camera in self.window.camera_widgets:
            detail = dict(state.debug_values).get('_camera', 'not available yet') if state.connection == 'connected' else 'offline'
            camera.setToolTip(camera.toolTip() + '\nReadback: ' + detail)

    def close(self):
        self.cancel_drag()
