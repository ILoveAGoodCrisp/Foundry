"""GUI entry point and explicit command-line handoff from Blender."""
import argparse
import logging
from pathlib import Path
import sys

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QMessageBox

from .settings import GAMES, Project, Settings
from .window import MainWindow


def parser():
    result = argparse.ArgumentParser(description='Mantini standalone task and animation editor')
    result.add_argument('--project', help='Editing kit root')
    result.add_argument('--project-name', default='')
    result.add_argument('--game', choices=GAMES, default='reach')
    result.add_argument('--tags', default='', help='Tags directory, absolute or relative to the project')
    result.add_argument('--data', default='', help='Data directory, absolute or relative to the project')
    result.add_argument('--preset', help='Open a Mantini XML or JSON task set')
    result.add_argument('--theme', choices=('light', 'dark'))
    result.add_argument('--settings', help='Override the app settings file (useful for isolated checks)')
    result.add_argument('--smoke-test', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--live-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--performance-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--debug-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--spatial-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--playlist-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--simple-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--legacy-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--game-check', metavar='REPORT', help=argparse.SUPPRESS)
    result.add_argument('--scenario-check', metavar='REPORT', help=argparse.SUPPRESS)
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    settings = Settings(args.settings)
    report = args.smoke_test or args.live_check or args.performance_check or args.debug_check or args.spatial_check or args.playlist_check or args.simple_check or args.legacy_check or args.game_check or args.scenario_check
    if report and not args.settings:
        settings = Settings(Path(report).with_suffix('.settings.json'))
    if args.theme:
        settings.values['theme'] = args.theme
    app = QApplication([sys.argv[0]])
    app.setApplicationName('Mantini')
    app.setOrganizationName('Foundry')
    app.setStyle('Fusion')
    app.setFont(QFont('Segoe UI', 9))
    log_path = settings.path.parent / 'mantini.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    from logging.handlers import RotatingFileHandler
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(log_path, maxBytes=2_000_000, backupCount=2, encoding='utf-8')])
    def exception_hook(kind, value, trace):
        logging.error('Unhandled error', exc_info=(kind, value, trace))
        if report:
            Path(report).write_text(str(value), encoding='utf-8')
            app.exit(1)
        else:
            QMessageBox.critical(None, 'Mantini error', f'{value}\n\nDetails: {log_path}')
    sys.excepthook = exception_hook
    project = Project(str(Path(args.project).resolve()), args.game, args.project_name, args.tags, args.data) if args.project else None
    window = MainWindow(settings, project)
    if args.preset:
        window.open_path(args.preset)
    window.show()
    if args.smoke_test:
        from .smoke import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.smoke_test)))
    elif args.live_check:
        from .live_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.live_check)))
    elif args.performance_check:
        from .performance_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.performance_check)))
    elif args.debug_check:
        from .debug_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.debug_check)))
    elif args.spatial_check:
        from .spatial_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.spatial_check)))
    elif args.playlist_check:
        from .playlist_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.playlist_check)))
    elif args.simple_check:
        from .simple_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.simple_check)))
    elif args.legacy_check:
        from .legacy_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.legacy_check)))
    elif args.game_check:
        from .game_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.game_check)))
    elif args.scenario_check:
        from .scenario_check import run
        QTimer.singleShot(150, lambda: run(app, window, Path(args.scenario_check)))
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
