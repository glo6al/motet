"""Per-answer, in-memory self proposals and explicit page approval parsing.

Staging grants no consent and writes nothing. The publication gate, current
card reservation and owner authentication remain server responsibilities.
"""
from dataclasses import dataclass
import json
import re
from types import MappingProxyType

import motet_self_gate as gate
import motet_self_history as history
from officer_instructions import _parse_skill
from officer_self import snapshot_from_verified


SELF_CHANGE_TOOL = {
    'name': 'propose_self_change',
    'description': (
        'Propose exact full replacement text for one active self file. Compare it '
        'with RULES, IDENTITY, SOUL, VOCABULARY and the edited card body. Declare '
        'each clash using an exact quote from the question\'s active base. Empty '
        'conflicts is required when none are found. Only the shared notes grammar '
        'may be direct; other changes become suggestions for the owner. This '
        'tool never approves or applies a suggestion.'),
    'input_schema': {
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'file': {'type': 'string'}, 'text': {'type': 'string'},
            'reason': {'type': 'string'},
            'conflicts': {'type': 'array', 'items': {
                'type': 'object', 'additionalProperties': False,
                'properties': {'file': {'type': 'string'}, 'quote': {'type': 'string'},
                               'why': {'type': 'string'}},
                'required': ['file', 'quote', 'why']}},
        },
        'required': ['file', 'text', 'reason', 'conflicts'],
    },
}


class StageError(ValueError):
    """A proposal was refused without altering this answer's staged items."""


def _identity(snapshot):
    if (getattr(snapshot, 'state', None) != 'active'
            or type(snapshot.running_generation) is not int or snapshot.running_generation < 1
            or not isinstance(snapshot.manifest_sha256, str)
            or re.fullmatch(r'[a-f0-9]{64}', snapshot.manifest_sha256) is None):
        raise StageError('Self changes need the active self from this question.')
    return {'generation': snapshot.running_generation, 'manifest_sha256': snapshot.manifest_sha256}


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip()) and '\x00' not in value


@dataclass(frozen=True)
class StagedItem:
    file: str
    text: str
    reason: str
    conflicts: tuple
    route: str
    base_sha256: str
    card_body: object = None


class Stage:
    """Capture the actual prompt snapshot, never a later disk or runtime read."""
    def __init__(self, snapshot, request_id):
        if not _nonempty(request_id) or len(request_id) > 200 or any(ord(c) < 32 for c in request_id):
            raise StageError('A self proposal needs its question request id.')
        self._snapshot = snapshot
        self._base = _identity(snapshot)
        self.request_id = request_id
        active_cards = {'skills/' + card.skill + '.md' for card in snapshot.bundle.skills}
        self._roster = frozenset(snapshot.texts) & (frozenset(history.CORE_FILES) | active_cards)
        self._items = []

    @property
    def base(self):
        return MappingProxyType(dict(self._base))

    @property
    def items(self):
        return tuple(self._items)

    @property
    def cards(self):
        return tuple(item for item in self._items if item.route == 'card')

    @property
    def direct_files(self):
        return MappingProxyType({item.file: item.text for item in self._items if item.route == 'direct'})

    def stage(self, file, text, reason, conflicts, *, current_snapshot):
        if _identity(current_snapshot) != self._base:
            raise StageError('The self-change base moved; ask again before proposing it.')
        if not isinstance(file, str) or file not in self._roster:
            raise StageError('That file is outside the active self.')
        if any(item.file == file for item in self._items):
            raise StageError('Only one proposal per file is allowed in an answer.')
        if not isinstance(text, str) or not _nonempty(reason):
            raise StageError('A proposal needs exact text and a reason.')
        try:
            raw = text.encode('utf-8')
            if len(raw) > history.MAX_FILE_BYTES:
                raise StageError('A self file exceeds the active file size limit.')
            history.decode_text(raw)
            if not text.strip() or '\r' in text.replace('\r\n', '\n'):
                raise StageError('A self file has invalid text.')
        except (UnicodeError, history.SelfError) as error:
            raise StageError(str(error)) from None
        if not isinstance(conflicts, list):
            raise StageError('Declare conflicts as a list, even when it is empty.')
        grounded = []
        for clash in conflicts:
            if (not isinstance(clash, dict) or set(clash) != {'file', 'quote', 'why'}
                    or not isinstance(clash['file'], str) or clash['file'] not in self._roster
                    or not _nonempty(clash['quote'])
                    or not _nonempty(clash['why'])
                    or clash['quote'] not in self._snapshot.texts[clash['file']]):
                raise StageError('Quote the exact sentence it clashes with.')
            grounded.append(MappingProxyType(dict(clash)))
        old = self._snapshot.texts[file]
        if old == text:
            raise StageError('The proposed text is already active.')
        card_body = None
        if file.startswith('skills/'):
            try:
                before = _parse_skill(file[7:-3], old.replace('\r\n', '\n'))
                after = _parse_skill(file[7:-3], text.replace('\r\n', '\n'))
                if before.tools != after.tools:
                    raise StageError('A skill\'s tools cannot change through a self edit.')
                card_body = self._snapshot.bodies[file]
            except ValueError as error:
                raise StageError(str(error)) from None
        direct = not grounded and gate.check(file, old, text,
                    owned=self._snapshot.owned.get(file) is not None,
                    vocabulary=self._snapshot.texts['VOCABULARY.md'])
        if direct:
            candidate = dict(self._snapshot.texts)
            candidate.update(self.direct_files)
            candidate[file] = text
            owned = dict(self._snapshot.owned)
            for name in (*self.direct_files, file):
                body, _ = gate.split_notes(candidate[name])
                owned[name] = self._snapshot.running_generation + 1 if candidate[name][len(body):] else None
            try:
                snapshot_from_verified(self._snapshot.running_generation + 1, '0' * 64,
                                       candidate, self._snapshot.built_text, owned=owned)
            except (ValueError, history.SelfError) as error:
                raise StageError(str(error)) from None
        else:
            if file.startswith('skills/'):
                from officer_prompt import MAX_SKILL_REPLY_CHARS
                reply = {'skill': after.skill, 'name': after.name, 'use_when': after.use_when,
                         'tools': list(after.tools), 'instructions': after.instructions}
                if len(json.dumps(reply)) > MAX_SKILL_REPLY_CHARS:
                    raise StageError('An active card exceeds the tool result limit.')
            if len(self.cards) >= 3:
                raise StageError('Only three suggestions are allowed in an answer.')
        lead = '\n'.join("Clashes with %s: '%s'" % (clash['file'], clash['quote']) for clash in grounded)
        item = StagedItem(file, text, (lead + '\n' if lead else '') + reason,
                          tuple(grounded), 'direct' if direct else 'card', history.sha256(old), card_body)
        self._items.append(item)
        return item


_YES = frozenset(('yes', 'yes please', 'yes please add', 'yes add it', 'add it', 'apply it', 'apply'))
_HEDGE = re.compile(r'^(?:should|shall|do|does|can|could|would|will|is|are|what|why|how|which|maybe|perhaps|not)\b')


def typed_yes(text):
    """Recognize only the design's seven phrases; this is not authorization."""
    if not isinstance(text, str) or '?' in text:
        return False
    value = text.strip().casefold()
    if _HEDGE.match(value):
        return False
    value = ' '.join(value.replace(',', '').split()).rstrip('.!')
    return value in _YES


def approval_binding(text, approve, *, owner_authenticated, fresh, resumed=False, retry=False):
    """Return the explicit Reply-chip binding only for a fresh owner question.

    Flags must be supplied from server request provenance, never model content.
    The caller still reserves the current open/valid card by id and exact digest.
    """
    if (owner_authenticated is not True or fresh is not True or resumed is not False
            or retry is not False or not typed_yes(text) or not isinstance(approve, dict)
            or set(approve) != {'card_id', 'sha256'}):
        return None
    card_id, digest = approve['card_id'], approve['sha256']
    if (not _nonempty(card_id) or len(card_id) > 200 or any(ord(c) < 32 for c in card_id)
            or not isinstance(digest, str) or re.fullmatch(r'[a-f0-9]{64}', digest) is None):
        return None
    return MappingProxyType(dict(approve))
