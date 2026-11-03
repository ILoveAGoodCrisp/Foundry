from PySide6.QtGui import QColor, QPalette


def apply_theme(app, theme):
    """Use the same dense desktop geometry in both themes; no OS-theme dependency."""
    dark = theme == 'dark'
    palette = QPalette()
    colors = {
        'Window': '#292c30' if dark else '#eeeeec',
        'WindowText': '#eceef0' if dark else '#202326',
        'Base': '#202226' if dark else '#ffffff',
        'AlternateBase': '#2b2e33' if dark else '#f4f5f7',
        'Text': '#eceef0' if dark else '#202326',
        'Button': '#373b40' if dark else '#e7e8ea',
        'ButtonText': '#eceef0' if dark else '#202326',
        'Highlight': '#356da7' if dark else '#3678ba',
        'HighlightedText': '#ffffff',
        'ToolTipBase': '#383c42' if dark else '#ffffe1',
        'ToolTipText': '#f3f4f5' if dark else '#202326',
        'PlaceholderText': '#a6aab1' if dark else '#666c73',
        'Light': '#51565e' if dark else '#ffffff',
        'Mid': '#4b5058' if dark else '#b8bdc3',
        'Dark': '#17191c' if dark else '#8a9199',
    }
    for role, color in colors.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(color))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor('#888d94' if dark else '#7a8088'))
    app.setPalette(palette)
    border = '#535861' if dark else '#b6bbc2'
    app.setStyleSheet(f'''
        QGroupBox {{ border: 1px solid {border}; margin-top: 9px; padding: 9px 7px 7px; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 3px; }}
        QPushButton {{ padding: 4px 9px; min-height: 19px; }}
        QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{ min-height: 23px; }}
        QTabWidget::pane {{ border: 1px solid {border}; }}
        QTabBar::tab {{ padding: 7px 11px; }}
        QSplitter::handle {{ background: {border}; }}
        QToolTip {{ border: 1px solid {border}; padding: 5px; }}
        QPushButton[run="true"] {{ background: {'#345f40' if dark else '#b8efb3'}; }}
    ''')
