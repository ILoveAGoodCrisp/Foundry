"""Reconnect policy and user-facing states shared by both scenario sync owners."""
import time

from .object_transform import key

RETRY_INTERVAL = 1.0


def model_context(session):
    process=session.process
    profile=getattr(getattr(process,'image',None),'profile',None)
    if getattr(profile,'tool',None)=='sapien':
        # Sapien's tag-name allocator can change while adding a preview player
        # or publishing edited blocks. Retry only torn read-only snapshots; a
        # successfully observed new map/epoch still fails the owner's guard.
        from .sapien_sync_native import model_context as stable_context
        return stable_context(process)
    return process.model_context()


def error_state(message):
    text = message.casefold()
    if any(word in text for word in ('not currently present', 'no longer exists', 'not found', 'invalid object')):
        return 'Missing in game'
    if any(word in text for word in ('connection', 'reconnect', 'loaded map', 'waiting', 'timed out', 'timeout')):
        return 'Waiting to reconnect'
    return 'Sync blocked'


class Reconnect:
    """Wait for a stable scenario; object sync stays pinned unless opted out."""
    def __init__(self, context, connections, *, follow_scenario=False):
        self.scenario = key(context[0]).removesuffix('.scenario')
        self.follow_scenario = follow_scenario
        self.token = (context, connections)
        self.observed = None
        self.since = 0
        self.waiting = ''

    def poll(self, session, *, now=None):
        now = time.monotonic() if now is None else now
        try:
            info = session.info()
            if info.state != 'connected':
                return self.pause('Waiting for game connection')
            context = model_context(session)
            if not context[0]: return self.pause('Waiting for scenario to load')
            if not self.follow_scenario and key(context[0]).removesuffix('.scenario') != self.scenario:
                return self.pause('Waiting for the original scenario to load')
        except (OSError, ValueError, RuntimeError):
            return self.pause('Waiting for scenario to load')
        token = context, info.connections
        if token == self.token and not self.waiting: return token
        self.waiting = 'Waiting to reconnect'
        if token != self.observed:
            self.observed, self.since = token, now
        return token if now-self.since >= .5 else None

    def pause(self, message):
        self.waiting = message
        self.observed = None
        return None

    def accept(self, token):
        self.token = token
        self.observed = None
        self.waiting = ''
