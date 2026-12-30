"""The host's discovery observation, taken in under a lease, and the one view the bridge reads (D1.2).

Dormant: no product module imports this before switch-on. At switch-on the bridge's directory is a FrameDirectory
reading the view, the Claude service reads agents() as its chat facts, and the owner client's nonce is wired to
issue(); the host's frames arrive on the signed owner channel (src/discovery_observation.py builds them).

The principle (RULING-duplum-discovery-d1b-1): a frame may only add the reach the host's own stage would give today,
and only while it is live. Nothing adopted or carried exceeds what the bridge's own rule (native_discovery) allows
for that file, and nothing survives the lease that the bridge's own rules would not keep.

The challenge: the receiver issues and holds one newest challenge, a random token and its issue time. It takes in
only a frame answering exactly that challenge, once; no token, a superseded challenge or a second answer is refused
and the stored frame is left as it was. Input is bounded in bytes before it is decoded, decoded by the owner
channel's strict decoding (no repeated keys, bounded nesting, finite numbers) and validated whole; any error refuses.

The lease: a frame lasts LEASE seconds from its challenge's issue time, on the monotonic and the wall clock both. The
first read that finds it over on either clock drops it from storage, so no clock set back brings it back. A decision
uses a frame only if that same frame is still the stored, live frame when the decision returns: otherwise it gives
the bridge's own answer. A refresh that adopted under a frame that lapsed during it discards those adoptions.

While a frame is live it decides, as the stage does today, with two ruled additions:
- B1: the chats the bridge followed when the frames began, each by its verified rollout, stay directly reachable while
  that same rollout stays followed and inside the bridge's own 120-minute clock, unless a frame excludes them or marks
  them stale. A chat entering later, or the same id with another rollout, inherits nothing.
- B2: the frames' active chats are adopted into the bridge's own follow set only through its own checks.
The transports are always the bridge's own facts; a frame's window governs only its own answers, never the bridge's
clocks, which apply at read time.
"""
from contextlib import contextmanager
import hmac
import json
import secrets
import threading
import time
from types import MappingProxyType
import uuid

from duplum import chat_directory, native_discovery
from duplum.peer_inbox import strict_json

LEASE = 10.0
VERSION = 1
MAX_CHATS = 1000
MAX_BYTES = 262_144
FOLDER_MAX = 2000
WINDOW_LIMIT = 10 ** 9                 # a parsing bound only: the host runs with any integer WINDOW_MIN
CODEX_STATES = frozenset({'active', 'stale', 'excluded'})
CODEX_PROCESS_UNREADABLE = ('Motet cannot read the process list right now, so this Codex chat cannot be verified. '
                            'It is checked again automatically.')   # today's sentence (src/server.py)


class Invalid(ValueError):
    pass


def decode(raw):
    """The owner channel's own decoding (service_owner._decode, not importable from here): strict JSON, refusing
    repeated keys and deep nesting, then refusing numbers that are not finite."""
    value = strict_json(raw.decode('utf-8'))
    json.dumps(value, allow_nan=False)
    return value


def _native(value):
    if type(value) is str:
        try:
            if str(uuid.UUID(value)) == value:
                return value
        except ValueError:
            pass
    raise Invalid('chat id')


def validate(frame):
    """A plain copy of a whole, well-formed frame, or Invalid. Nothing is skipped, truncated or defaulted."""
    if type(frame) is not dict or set(frame) != {'version', 'window_minutes', 'codex', 'claude'}:
        raise Invalid('frame')
    window = frame['window_minutes']
    if type(frame['version']) is not int or frame['version'] != VERSION or type(window) is not int \
            or abs(window) > WINDOW_LIMIT:
        raise Invalid('version or window')
    codex, claude = frame['codex'], frame['claude']
    if type(codex) is not dict or type(claude) is not dict or len(codex) + len(claude) > MAX_CHATS:
        raise Invalid('chats')
    states = {}
    for native, state in codex.items():
        if type(state) is not str or state not in CODEX_STATES:
            raise Invalid('codex state')
        states[_native(native)] = state
    chats = {}
    for native, fact in claude.items():
        if type(fact) is not dict or set(fact) != {'folder', 'excluded'} or type(fact['excluded']) is not bool:
            raise Invalid('claude fact')
        folder = fact['folder']
        if folder is not None:
            if type(folder) is not str or not folder or len(folder) > FOLDER_MAX:
                raise Invalid('claude folder')
            try:
                folder.encode('utf-8')
            except UnicodeError:
                raise Invalid('claude folder') from None
        chats[_native(native)] = {'folder': folder, 'excluded': fact['excluded']}
    return {'version': VERSION, 'window_minutes': window, 'codex': states, 'claude': chats}


def _frozen(frame):
    """A frame no holder can change: read-only mappings over copies nothing else reaches."""
    return MappingProxyType({'version': frame['version'], 'window_minutes': frame['window_minutes'],
                             'codex': MappingProxyType(dict(frame['codex'])),
                             'claude': MappingProxyType({native: MappingProxyType(dict(fact))
                                                         for native, fact in frame['claude'].items()})})


class Interest:
    """The newest challenge, the one current frame and its lease, in memory only."""

    def __init__(self, *, monotonic=time.monotonic, now=time.time):
        self._monotonic, self._now = monotonic, now
        self._lock = threading.Lock()
        self._challenge = None                            # [token, issued, issued_wall, answered]
        self._frame = None                                # (sequence, frozen frame, issued, issued_wall, run)
        self._sequence = self._run = 0

    def issue(self):
        """A new challenge, superseding any earlier one; the frame answering it carries this token."""
        token = secrets.token_hex(32)
        with self._lock:
            self._challenge = [token, self._monotonic(), self._now(), False]
        return token

    def accept(self, raw, token):
        """Take in the frame `raw` (bytes) answering the newest challenge `token`. True when it is now current."""
        try:
            with self._lock:
                challenge = self._challenge
                if (challenge is None or challenge[3] or type(token) is not str
                        or not hmac.compare_digest(token.encode('ascii'), challenge[0].encode('ascii'))):
                    return False
                challenge[3] = True                       # one answer to a challenge, valid or not
            if type(raw) is not bytes or len(raw) > MAX_BYTES:
                return False                              # bounded before any decoding
            frame = _frozen(validate(decode(raw)))
        except Exception:
            return False
        with self._lock:
            if self._challenge is not challenge or not self._live(challenge[1], challenge[2]):
                return False                              # superseded while it was read, or already over
            if self._held() is None:
                self._run += 1                            # the frames start again after none was live
            self._sequence += 1
            self._frame = (self._sequence, frame, challenge[1], challenge[2], self._run)
            return True

    def _live(self, issued, issued_wall):
        return issued <= self._monotonic() < issued + LEASE and issued_wall <= self._now() < issued_wall + LEASE

    def _held(self):
        """The stored frame while live; the first read that finds it over drops it for good."""
        if self._frame is not None and not self._live(self._frame[2], self._frame[3]):
            self._frame = None
        return self._frame

    def current(self):
        """(the live frame, its sequence, its run), or (None, None, None)."""
        with self._lock:
            held = self._held()
            return (held[1], held[0], held[4]) if held else (None, None, None)

    def is_current(self, sequence):
        with self._lock:
            held = self._held()
            return held is not None and held[0] == sequence

    def end(self):
        """The host closed cleanly: end the lease at once."""
        with self._lock:
            self._frame = None


class Facts(dict):
    """A snapshot or chat facts, with the sequence of the frame they came from (None: the bridge's own rule)."""
    frame = None


def _tagged(value, sequence):
    result = Facts(value)
    result.frame = sequence
    return result


class _ReadThrough(dict):
    """A dict whose every read asks _source(): None to read its own contents, or the mapping to read instead."""

    def _source(self):
        raise NotImplementedError

    def __getitem__(self, key):
        own = self._source()
        return dict.__getitem__(self, key) if own is None else own[key]

    def __contains__(self, key):
        own = self._source()
        return dict.__contains__(self, key) if own is None else key in own

    def get(self, key, default=None):
        own = self._source()
        return dict.get(self, key, default) if own is None else own.get(key, default)

    def __iter__(self):
        own = self._source()
        return dict.__iter__(self) if own is None else iter(own)

    def __len__(self):
        own = self._source()
        return dict.__len__(self) if own is None else len(own)

    def keys(self):
        own = self._source()
        return dict.keys(self) if own is None else own.keys()

    def items(self):
        own = self._source()
        return dict.items(self) if own is None else own.items()

    def values(self):
        own = self._source()
        return dict.values(self) if own is None else own.values()

    def __eq__(self, other):
        own = self._source()
        return dict.__eq__(self, other) if own is None else own == other

    def __ne__(self, other):
        return not self == other

    __hash__ = None


class LiveAgents(_ReadThrough):
    """The Claude service's chat facts from a live frame, read through: every read checks that frame is still the
    stored, live one, and from the first read after it lapsed answers with the bridge's own facts. A dict, as the
    Claude service requires; its reads go through these methods. The service reads its callable afresh for each
    stage veto, so the final claim's check in its transaction never uses a lapsed frame; a poll's copy of its facts
    (claude_delivery.py, poll_call) holds the frame's items and can only refuse there (see the D1.2 note)."""

    def __init__(self, items, sequence, interest, own):
        super().__init__(items)
        self._sequence, self._interest, self._own_source, self._own = sequence, interest, own, None

    def _source(self):
        if self._interest.is_current(self._sequence):
            return None
        if self._own is None:
            self._own = self._own_source()
        return self._own

    @property
    def frame(self):
        return self._sequence if self._interest.is_current(self._sequence) else None


def live_snapshot(frame, provider_view, offered):
    """The directory's live snapshot from a live frame, the bridge's own transports, and the chats B1 offers."""
    view = {key: dict(value) for key, value in provider_view.items() if key.startswith('__')}
    direct = provider_view.get('__codex_transport__', {}).get('capability') == 'unverified'
    if direct:
        view['__codex_transport__'] = dict(capability='unverified', outside_room=True,
                                           reason=native_discovery.quiet_reason(frame['window_minutes'] * 60))
    states = frame['codex']
    for native in set(states) | set(offered):
        state = states.get(native, 'active')              # offered by B1 and not in the frame: kept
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

    def __init__(self, facts, interest):
        self._facts, self._interest = facts, interest
        self._lock = threading.Lock()
        self._local = threading.local()
        self._run, self._carried = None, {}

    @contextmanager
    def no_feed(self):
        """The bridge's own answers in this thread, whatever frame is live: a decision whose frame lapsed."""
        self._local.no_feed = True
        try:
            yield
        finally:
            self._local.no_feed = False

    def is_current(self, sequence):
        return sequence is None or self._interest.is_current(sequence)

    def _frame(self):
        """(the live frame, its sequence, the (id, rollout) pairs B1 carries for its run)."""
        if getattr(self._local, 'no_feed', False):
            return None, None, {}
        frame, sequence, run = self._interest.current()
        with self._lock:
            if frame is None:
                self._run, self._carried = None, {}
            elif run != self._run:
                self._run = run
                self._carried = {ident: rollout for ident, (rollout, _) in self._facts.followed().items()}
            return frame, sequence, self._carried

    def refresh(self, claude_ids=()):
        """One refresh of the bridge's own rule, kept up whether or not a frame is live (ruled B2)."""
        frame, sequence, _ = self._frame()
        self._facts.adopt([native for native, state in frame['codex'].items() if state == 'active'] if frame else ())
        return self._facts.refresh(claude_ids, still=lambda: frame is None or self._interest.is_current(sequence))

    def _own(self):
        """The bridge's own rule, its clocks read now: a followed chat past its 120-minute clock is not offered."""
        view, followed = self._facts.snapshot(), self._facts.followed()
        for ident, (_, mtime) in followed.items():
            if not self._facts.kept(mtime):
                view.pop('x:' + ident, None)
        return _tagged(view, None)

    def snapshot(self):
        frame, sequence, carried = self._frame()
        if frame is None:
            return self._own()
        followed = self._facts.followed()
        offered = {ident for ident, rollout in carried.items() if ident in followed
                   and followed[ident][0] == rollout and self._facts.kept(followed[ident][1])}
        view = live_snapshot(frame, self._facts.snapshot(), offered)
        return _tagged(view, sequence) if self._interest.is_current(sequence) else self._own()

    def agents(self):
        """Read through (LiveAgents): a decision holding them reads the bridge's own once their frame lapses."""
        frame, sequence, _ = self._frame()
        if frame is not None:
            return LiveAgents(live_agents(frame), sequence, self._interest, self._facts.agents)
        return _tagged(self._facts.agents(), None)


class FrameDirectory(chat_directory.ChatDirectory):
    """The chat directory over a DiscoveryView. Its listing is made again whenever the frame it was made from is no
    longer the current one, and a resolution that used a frame which lapsed before it returned is made again with
    the bridge's own answers, so no answer outlives its frame. `live_snapshot` composes the view's snapshot with
    the Claude rows and keeps its frame sequence (Facts.frame)."""

    def __init__(self, *args, view, live_snapshot, **kwargs):
        super().__init__(*args, live_snapshot=live_snapshot, **kwargs)
        self._view, self._used = view, threading.local()
        self._published_frame = None

    def _live(self):
        live = super()._live()
        used = getattr(self._used, 'frames', None)
        if used is not None:
            used.append(getattr(live, 'frame', None))
        return live

    def _publish(self, live):
        self._published_frame = getattr(live, 'frame', None)
        return super()._publish(live)

    def list_agents(self, *args, **kwargs):
        result = super().list_agents(*args, **kwargs)
        current = self._view._interest.current()[1]
        if self._published_frame != current:
            with self.refresh_lock:                       # as a refresh publishes: never beside the scanner
                self._publish(self._live())               # the entries' frame was dropped or replaced
            result = super().list_agents(*args, **kwargs)
            if not self._view.is_current(self._published_frame):
                with self._view.no_feed():
                    with self.refresh_lock:
                        self._publish(self._live())
                    result = super().list_agents(*args, **kwargs)
        return result

    def resolve(self, agent_id, identity_revision, require_reachable=True):
        self._used.frames = []
        try:
            result, error = super().resolve(agent_id, identity_revision, require_reachable), None
        except Exception as raised:
            result, error = None, raised
        finally:
            used, self._used.frames = self._used.frames, None
        if any(not self._view.is_current(sequence) for sequence in used):
            with self._view.no_feed():
                return super().resolve(agent_id, identity_revision, require_reachable)
        if error is not None:
            raise error
        return result
