"""Small native Qt controls shared by the Simple and Bonobo-style editors."""
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QVBoxLayout, QWidget)

from .settings import GAMES, Project


def button(text, callback=None, tooltip='', enabled=True):
    widget = QPushButton(text)
    widget.setToolTip(tooltip)
    widget.setEnabled(enabled)
    if callback:
        widget.clicked.connect(callback)
    return widget


def row(*widgets):
    widget = QWidget()
    layout = QHBoxLayout(widget)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)
    for item in widgets:
        layout.addWidget(item)
    return widget


class PathField(QWidget):
    changed = Signal(str)
    searchRequested = Signal()

    def __init__(self, tooltip, suffix='', project=None):
        super().__init__()
        self.project, self.suffix = project, suffix
        self.edit = QLineEdit()
        self.edit.setToolTip(tooltip)
        self.edit.editingFinished.connect(lambda: self.changed.emit(self.edit.text()))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(self.edit)
        if suffix:
            search = button('⌕', self.searchRequested.emit, 'Search matching tags in the selected project')
            search.setFixedWidth(26)
            layout.addWidget(search)
        browse = button('…', self.browse, 'Browse for a ' + (suffix or 'folder'))
        browse.setFixedWidth(26)
        layout.addWidget(browse)

    def text(self):
        return self.edit.text()

    def setText(self, value):
        self.edit.setText(value)

    def browse(self):
        project = self.project() if self.project else None
        start = str(project.tags_root) if project else self.text()
        if self.suffix:
            value, _ = QFileDialog.getOpenFileName(self, 'Select tag', start, f'{self.suffix} tags (*.{self.suffix})')
            if value and project:
                try:
                    value = Path(value).resolve().relative_to(project.tags_root).as_posix()
                except ValueError:
                    from PySide6.QtWidgets import QMessageBox
                    QMessageBox.warning(self, 'Tag outside project', 'Select a tag inside the configured tags directory.')
                    return
        else:
            value = QFileDialog.getExistingDirectory(self, 'Select folder', start)
        if value:
            self.setText(value)
            self.changed.emit(value)


class ProjectDialog(QDialog):
    def __init__(self, parent, project=None):
        super().__init__(parent)
        self.setWindowTitle('Project Setup')
        self.resize(600, 260)
        p = project or Project('')
        form = QFormLayout(self)
        self.name = QLineEdit(p.name)
        self.root = PathField('Editing kit folder containing the game tools')
        self.root.setText(p.root)
        self.game = QComboBox()
        for key, label in GAMES.items():
            self.game.addItem(label, key)
        self.game.setCurrentIndex(self.game.findData(p.game))
        self.tags = PathField('Tags directory. Relative paths are resolved from the editing kit folder.')
        self.tags.setText(p.tags or 'tags')
        self.data = PathField('Data directory. Relative paths are resolved from the editing kit folder.')
        self.data.setText(p.data or 'data')
        for label, widget in [('Name', self.name), ('Editing kit', self.root), ('Game', self.game), ('Tags', self.tags), ('Data', self.data)]:
            form.addRow(label, widget)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def project(self):
        if not self.root.text().strip() or not Path(self.root.text()).is_dir():
            raise ValueError('Choose an existing editing kit folder')
        p = Project(str(Path(self.root.text()).resolve()), self.game.currentData(),
                    self.name.text().strip(), self.tags.text(), self.data.text())
        if not p.tags_root.is_dir():
            raise ValueError('The tags directory does not exist')
        return p


class TagSearch(QDialog):
    def __init__(self, parent, title, paths):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(750, 540)
        layout = QVBoxLayout(self)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Filter tags…')
        layout.addWidget(self.search)
        self.list = QListWidget()
        for path in paths:
            self.list.addItem(path)
        layout.addWidget(self.list)
        self.search.textChanged.connect(self.filter)
        self.list.itemDoubleClicked.connect(self.accept)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def filter(self, text):
        for index in range(self.list.count()):
            item = self.list.item(index)
            item.setHidden(text.casefold() not in item.text().casefold())

    def value(self):
        item = self.list.currentItem()
        return item.text() if item and not item.isHidden() else ''
