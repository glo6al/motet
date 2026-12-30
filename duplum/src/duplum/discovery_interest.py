"""The host's discovery observation, taken in under a lease, and the one view the bridge reads (D1.2).

Dormant: no product module imports this before switch-on. At switch-on the bridge's directory reads snapshot() as its
live snapshot and the Claude service reads agents() as its chat facts; the host's frames arrive on the signed owner
channel (src/discovery_observation.py builds them).

The lease (ruled, choice 3): a frame is whole or refused, kept in memory only, and lasts LEASE seconds from the time
the bridge issued the challenge it answered, on the monotonic clock and on the wall clock both, so a long sleep cannot
stretch it (a monotonic clock can stop during sleep). A frame answering a challenge no newer than the last accepted
one is refused: a late frame never renews, retargets or replaces a newer one. A refused frame changes nothing, and
neither extends nor partly replaces the last valid one. With no live frame, before the first one, or from the first
expired instant, the view is the bridge's own rule (native_discovery.ProviderFacts) unchanged.

While a frame is live it decides, as the stage decides today, with two ruled additions:
- A Codex chat the bridge follows under its own rule when the frames start stays directly reachable, while its own
  clock keeps it, unless a frame excludes it or marks it stale, so opening the host never makes a reachable chat
  unreachable (ruled B1). A chat the bridge starts following while frames are live is the host's to offer.
- The frame's active Codex chats are taken into the bridge's own follow set inside the 120-minute file clock, and
  the frame's window is the bridge's window, so closing the host drops nothing (ruled B2).
The transports (Codex desktop and queue, the Antigravity helper) are always the bridge's own facts. A Claude chat
present in the frame without a folder refuses; a Claude chat absent from it has no stage veto, as today.
"""
import json
import threading
import time
import uuid

from duplum import native_discovery

LEASE = 10.0
VERSION = 1
MAX_CHATS = 1000
MAX_BYTES = 262_144
FOLDER_MAX = 2000
WINDOW_MINUTES = (1, 1440)
CODEX_STATES = frozenset({'active', 'stale', 'excluded'})
CODEX_PROCESS_UNREADABLE = ('Motet cannot read the process list right now, so this Codex chat cannot be verified. '
                            'It is checked again automatically.')   # today's sentence (src/server.py)


class Invalid(ValueError):
    pass


def _native(value):
    if not isinstance(value, str):
        raise Invalid('chat id')
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise Invalid('chat id')


def validate(frame):
    """A copy of a whole, well-formed frame, or Invalid. Nothing is skipped, truncated or defaulted."""
    if type(frame) is not dict or set(frame) != {'version', 'window_minutes', 'codex', 'claude'}:
        raise Invalid('frame')
    window = frame['window_minutes']
    if frame['version'] != VERSION or type(frame['version']) is not int or type(window) is not int \
            or not WINDOW_MINUTES[0] <= window <= WINDOW_MINUTES[1]:
        raise Invalid('version or window')
    codex, claude = frame['codex'], frame['claude']
    if type(codex) is not dict or type(claude) is not dict or len(codex) + len(claude) > MAX_CHATS:
        raise Invalid('chats')
    states = {}
    for native, state in codex.items():
        if state not in CODEX_STATES or type(state) is not str:
            raise Invalid('codex state')
        states[_native(native)] = state
    chats = {}
    for native, fact in claude.items():
        if type(fact) is not dict or set(fact) != {'folder', 'excluded'} or type(fact['excluded']) is not bool:
            raise Invalid('claude fact')
        folder = fact['folder']
        if folder is not None and (type(folder) is not str or not folder or len(folder) > FOLDER_MAX):
            raise Invalid('claude folder')
        chats[_native(native)] = {'folder': folder, 'excluded': fact['excluded']}
    result = {'version': VERSION, 'window_minutes': window, 'codex': states, 'claude': chats}
    if len(json.dumps(result, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')) > MAX_BYTES:
        raise Invalid('size')
    return result


class Interest:
    """The one current frame and its lease, in memory only."""

    def __init__(self, *, monotonic=time.monotonic, now=time.time):
        self._monotonic, self._now = monotonic, now
        self._lock = threading.Lock()
        self._frame = self._issued = self._issued_wall = None
        self._run = 0                                     # counts unbroken runs of live frames

    def accept(self, frame, issued, issued_wall):
        """Take in a frame answering the challenge issued at `issued` (the bridge's monotonic clock) and
        `issued_wall` (its wall clock then). True when it is now the current frame."""
        try:
            frame = validate(frame)
        except Invalid:
            return False
        with self._lock:
            if self._issued is not None and not issued > self._issued:
                return False                              # no newer than the last accepted: never renews
            if not self._live(issued, issued_wall):
                return False                              # its lease would already be over
            if self._frame is None or not self._live(self._issued, self._issued_wall):
                self._run += 1                            # the frames start again after none was live
            self._frame, self._issued, self._issued_wall = frame, issued, issued_wall
            return True

    def _live(self, issued, issued_wall):
        return issued <= self._monotonic() < issued + LEASE and self._now() < issued_wall + LEASE

    def current(self):
        """(the live frame, its run), or (None, None) from the first expired instant."""
        with self._lock:
            if self._frame is None or not self._live(self._issued, self._issued_wall):
                return None, None
            return self._frame, self._run

    def end(self):
        """The host closed cleanly: end the lease at once rather than keep its facts for the rest of it."""
        with self._lock:
            self._frame = None


def live_snapshot(frame, provider_view, carried):
    """The directory's live snapshot from a live frame, the bridge's own transports, and the chats it followed when
    the frames began that its own clock still keeps."""
    view = {key: dict(value) for key, value in provider_view.items() if key.startswith('__')}
    direct = provider_view.get('__codex_transport__', {}).get('capability') == 'unverified'
    if direct:
        view['__codex_transport__'] = dict(capability='unverified', outside_room=True,
                                           reason=native_discovery.quiet_reason(frame['window_minutes'] * 60))
    states = frame['codex']
    for native in set(states) | set(carried):
        state = states.get(native, 'active')              # carried and not in the frame: kept (ruled B1)
        if state == 'active':
            view['x:' + native] = dict(capability='reachable', reason='') if direct else \
                dict(capability='unavailable', reason=native_discovery.TRANSPORT_DOWN)
        elif state == 'stale' and direct:
            view['x:' + native] = dict(capability='unverified', reason=CODEX_PROCESS_UNREADABLE)
    return view


def live_agents(frame):
    """The Claude service's chat facts from a live frame, as stage rows: the same checks give the same answers."""
    agents = {}
    for native, fact in frame['claude'].items():
        item = {'runtime': 'Claude'}
        if fact['folder'] is not None:
            item['cwd'] = fact['folder']
        if fact['excluded']:
            item['sub'] = True                            # claude_delivery.local_parent refuses it, as the stage's
        agents['c:' + native] = item
    return agents


class DiscoveryView:
    """The bridge's one discovery view: the host's live frame when there is one, otherwise its own rule."""

    def __init__(self, facts, interest, *, window_minutes=native_discovery.WINDOW_MINUTES):
        self._facts, self._interest, self._window = facts, interest, int(window_minutes)
        self._lock = threading.Lock()
        self._run, self._carried = None, frozenset()

    def _frame(self):
        """The live frame, and the chats the bridge followed when its run of frames began (ruled B1)."""
        frame, run = self._interest.current()
        with self._lock:
            if frame is None:
                self._run, self._carried = None, frozenset()
            elif run != self._run:
                self._run, self._carried = run, self._facts.following()
            return frame, self._carried

    def refresh(self, claude_ids=()):
        """One refresh of the bridge's own rule, kept up whether or not a frame is live (ruled B2)."""
        frame, _ = self._frame()
        self._facts.window = (frame['window_minutes'] if frame else self._window) * 60
        self._facts.adopt(native for native, state in frame['codex'].items() if state == 'active') if frame \
            else self._facts.adopt(())
        return self._facts.refresh(claude_ids)

    def snapshot(self):
        frame, carried = self._frame()
        provider = self._facts.snapshot()
        return provider if frame is None else live_snapshot(frame, provider, carried & self._facts.following())

    def agents(self):
        frame, _ = self._frame()
        return self._facts.agents() if frame is None else live_agents(frame)
