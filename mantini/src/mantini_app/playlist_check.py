"""Opt-in live marker and multi-entry playlist check, using an owned TagTest."""
from dataclasses import replace
import json
import sys
import time
import traceback

from PySide6.QtCore import QTimer
from mantini_core import mantini_tasks as tasks, mantini_playlist as playlists, remote_mantini as runtime
from .document import save_file
from .resource_ui import MarkerBrowser


def run(app, window, report):
    report.parent.mkdir(parents=True, exist_ok=True)
    app.setQuitOnLastWindowClosed(False)
    errors, checks, progress = [], [], set()
    window.error = lambda error: errors.append(str(error))
    window.setup.update(character='objects/characters/marine/ai/trooper.character', weapon='', variant='',
        vehicle='', team='human', weapon_up=True, origin={'x':0.,'y':0.})
    window.item = replace(window.item,main_count=2)
    window.render(); window.set_mode('advanced'); window.tabs.setCurrentIndex(1)
    paths=[]
    for count in (1,2):
        path=report.parent/f'entry-{count}.json'
        save_file(path,tasks.TaskSet(f'{count} actor(s)','Testing',
            (tasks.Task('WEAPON_UP',enabled=count==1), tasks.Task('WAIT',ticks=20)),
            scenario=window.item.scenario,main_count=count))
        paths.append(path)
    invalid_map=report.parent/'wrong-map.json'
    invalid_task=report.parent/'wrong-animation.json'
    missing_asset=report.parent/'missing-weapon.json'
    save_file(invalid_map,replace(tasks.read(paths[1]),scenario='levels/test/box/not_this_map'))
    save_file(invalid_task,replace(tasks.read(paths[1]),tasks=(tasks.Task('ANIMATION',animation='missing_animation'),)))
    save_file(missing_asset,replace(tasks.read(paths[1]),tasks=(tasks.Task('SPAWN_SQUAD',target='Extra'),),
        squads=(tasks.Squad('Extra',character=window.setup['character'],weapon='objects/missing_playlist_test.weapon'),)))
    panel=window.playlist
    panel.add_paths(paths); panel.list.setCurrentRow(0)
    panel.repeat.setValue(2); panel.repeat_changed()
    panel.save_path(report.parent/'playlist.json')
    phase,deadline='ready',time.monotonic()+170
    browser=future=outcome=handle=None
    timer=QTimer(window); timer.setInterval(80)

    def finish(result):
        nonlocal outcome,phase,deadline
        outcome,phase,deadline=result,'closing',time.monotonic()+30
        if browser is not None and not browser.closed: browser.reject()
        window.live_action('close_tool')

    def step():
        nonlocal phase,deadline,browser,future,handle
        try:
            state=window.live.state
            if phase=='closing':
                if not window.live_actions:
                    timer.stop(); report.write_text(json.dumps(outcome,indent=2)+'\n')
                    window.undo.clear(); panel.history.clear(); window.close()
                    def closed():
                        if window.isVisible(): QTimer.singleShot(50,closed)
                        else: app.exit(0 if outcome['ok'] else 1)
                    closed()
                elif time.monotonic()>deadline: raise TimeoutError('Closing owned TagTest timed out')
                return
            if errors or state.error and phase not in {'invalid_map','invalid_task'}:
                raise RuntimeError('; '.join(errors) or state.error)
            if time.monotonic()>deadline: raise TimeoutError(phase+': '+state.status)
            if window.live_actions or state.busy: return
            if phase=='ready' and state.ready:
                window.create_preview(); phase,deadline='spawn',time.monotonic()+45
            elif phase=='spawn' and state.preview:
                handle=window.live.session._mantini_state.rig.actor_handle
                browser=MarkerBrowser(window,window,runtime.Point(space='ACTOR',object_name='User Squad',actor_index=2),window.item.scenario)
                browser.show(); phase='tag_markers'
            elif phase=='tag_markers' and not browser.pending:
                assert browser.list.count()>1,browser.status.text()
                browser.read_live(); phase='live_markers'
            elif phase=='live_markers' and not browser.pending:
                assert browser.stamp and browser.list.count()>1,browser.status.text()
                browser.grab().save(str(report.parent/'markers-live.png'))
                browser.list.setCurrentRow(1); browser.accept()
                checks.append('offline and live marker catalogs for User Squad actor 2')
                future=window.live.submit('run_playlist',window.project,dict(window.setup),
                    (playlists.Entry(str(paths[0])),playlists.Entry(str(invalid_map))))
                phase='invalid_map'
            elif phase in {'invalid_map','invalid_task'} and future.done():
                try: future.result()
                except ValueError as exc:
                    assert 'entry 2' in str(exc).lower(),str(exc)
                else: raise AssertionError('Invalid later entry was accepted')
                assert window.live.session._mantini_state.rig.actor_handle==handle
                assert window.live.job is None
                checks.append(phase+' rejected before replacing the preview')
                if phase=='invalid_map':
                    future=window.live.submit('run_playlist',window.project,dict(window.setup),
                        (playlists.Entry(str(paths[0])),playlists.Entry(str(invalid_task))))
                    phase='invalid_task'
                else:
                    panel.run(); phase,deadline='playlist',time.monotonic()+60
            elif phase=='playlist' and window.live.job:
                job=window.live.job
                progress.add((state.playlist_index,state.cycle))
                if job.done:
                    assert job.status=='Playlist finished',job.status
                    assert (0,2) in progress and any(i==1 for i,c in progress),progress
                    rig=window.live.session._mantini_state.rig
                    assert len(rig.children)==1 and all(m.actor_handle for m in (rig,*rig.children))
                    checks.append('two saved entries, entry repeats, 1→2 actor count and completion')
                    window.create_preview(); phase='replacement'
            elif phase=='replacement' and state.preview:
                assert window.live.job is None
                window.live_action('stop',remove=True); phase='replacement_removed'
            elif phase=='replacement_removed' and not state.preview:
                checks.append('Create / Respawn after completion transfers cleanup ownership')
                panel.loop.click(); panel.run()
                phase,deadline='loop',time.monotonic()+60
            elif phase=='loop' and state.playlist_cycle>=2 and state.running:
                checks.append('full-playlist loop advances to its second pass')
                window.set_theme('dark'); window.grab().save(str(report.parent/'playlist-live-dark.png'))
                window.live_action('stop'); phase='stop'
            elif phase=='stop' and not state.running:
                checks.append('Stop Tasks cancels playlist playback')
                window.live_action('stop',remove=True); phase='remove'
            elif phase=='remove' and not state.preview:
                checks.append('owned preview removal after playlist stop')
                window.live_action('run_playlist',window.project,dict(window.setup),
                    (playlists.Entry(str(paths[0])),playlists.Entry(str(missing_asset))))
                phase,deadline='asset_failure',time.monotonic()+45
            elif phase=='asset_failure' and window.live.job and window.live.job.done:
                assert 'Playlist stopped:' in window.live.job.status and 'Tag does not exist' in window.live.job.status,window.live.job.status
                assert window.live.job.current.future is not None
                window.live_action('stop',remove=True); phase='failure_removed'
            elif phase=='failure_removed' and not state.preview:
                checks.append('later CREATE rejection retains cleanup ownership; Remove Preview succeeds')
                finish(dict(ok=True,frozen=bool(getattr(sys,'frozen',False)),checks=checks,progress=sorted(progress)))
        except Exception:
            if phase=='closing':
                timer.stop(); report.write_text(json.dumps(dict(ok=False,error=traceback.format_exc()),indent=2)); app.exit(1)
            else: finish(dict(ok=False,phase=phase,checks=checks,error=traceback.format_exc()))
    timer.timeout.connect(step); timer.start(); window.launch_tool()
