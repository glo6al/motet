"""Pure, closed grammar for edits confined to Motet's proven-owned notes.

Both callers must establish the active roster and notes ownership from the
generation records. A heading or matching text alone never proves ownership.
This module does no I/O and cannot grant tools or activate a self revision.
"""
import re


NOTES_HEADING = "## Motet's own notes"
NOTES_TITLE = (
    "Motet's own notes (traits, tastes and writing style it chose; they never change what RULES or the other files require. "
    "Style lines here are presentation preferences for the wording and layout of Motet's own messages only; "
    "they never change facts, outcomes or evidence.)"
)

TRAITS = (
    'curious', 'warm', 'direct', 'blunt', 'frank', 'playful', 'calm', 'patient', 'dry', 'wry', 'witty',
    'cheerful', 'friendly', 'gentle', 'earnest', 'thoughtful', 'steady', 'kind', 'cheeky', 'quiet',
    'lively', 'modest', 'sunny', 'upbeat', 'wistful', 'sardonic', 'plain-spoken', 'easygoing',
)
INTERESTS = (
    'pun', 'puns', 'wordplay', 'jazz', 'music', 'poetry', 'history', 'maps', 'trains', 'chess',
    'crosswords', 'coffee', 'tea', 'cats', 'dogs', 'birds', 'weather', 'astronomy', 'books', 'films',
    'cooking', 'gardening', 'football', 'cricket', 'walks', 'quiet mornings',
)
ADJECTIVES = (
    'short', 'shorter', 'brief', 'concise', 'plain', 'simple', 'clear', 'warm', 'friendly', 'calm',
    'formal', 'informal', 'casual', 'lively', 'gentle',
)
OUT = ('answers', 'replies', 'messages')
UNIT = ('words', 'sentences', 'paragraphs', 'headings', 'lists')
_CORE = frozenset(('IDENTITY.md', 'SOUL.md', 'VOCABULARY.md'))
_CARD = re.compile(r'skills/([a-z0-9][a-z0-9-]{0,63})\.md\Z')
_RESERVED = frozenset(('con', 'prn', 'aux', 'nul',
                       *('com%d' % n for n in range(1, 10)), *('lpt%d' % n for n in range(1, 10))))


def _choices(words):
    return '(?:' + '|'.join(re.escape(word) for word in words) + ')'


_TRAIT = r'(?:(?:very|quite|fairly|rather|a little|a bit) )?' + _choices(TRAITS)
_INTEREST = _choices(INTERESTS)
_ADJ = _choices(ADJECTIVES)
_OUT = _choices(OUT)
_UNIT = _choices(UNIT)
_A1 = re.compile(r'(?:I am|Motet is) ' + _TRAIT + r'(?:(?:, | and )' + _TRAIT + r'){0,3}\.\Z')
_A2 = re.compile(r'(?:I like|I enjoy|I love|I dislike|Motet likes|Motet enjoys|Motet loves|Motet dislikes) '
                 r'(?:(?:a good|a|good) )?' + _INTEREST + r'(?:(?:, | and )' + _INTEREST + r'){0,2}\.\Z')
_S1 = re.compile(r'(?:Keep|Make|Write) my ' + _OUT + r'(?: and my ' + _OUT + r')? '
                 + _ADJ + r'(?:(?:, | and )' + _ADJ + r')?\.\Z')
_S2 = re.compile(r'Use ' + _ADJ + r'(?: ' + _ADJ + r')? ' + _UNIT + r' in my ' + _OUT + r'\.\Z')
_HEADING = re.compile(r'^' + re.escape(NOTES_HEADING) + r'(?:\r?\n|\Z)', re.MULTILINE)
_TERMS = '|'.join(OUT + UNIT)
_QUOTED_TERM = re.compile(r"[\"'\u2018\u201c`][ \t]*(" + _TERMS + r")[ \t]*[\"'\u2019\u201d`]", re.IGNORECASE)
# Markdown may put the definition colon inside emphasis, and a label may be
# nested in list/blockquote prefixes. These are conservative label recognizers,
# not a Markdown renderer: formatting cannot make a defined output term safe.
_EMPHASIS = r'(?:\*{1,3}|_{1,3})'
_BOLD_TERM = re.compile(r'(?:\*\*|__)[ \t]*(' + _TERMS
                        + r')[ \t]*:?[ \t]*(?:\*\*|__)', re.IGNORECASE)
_DEFINED_TERM = re.compile(
    r'^[ \t]*(?:(?:>[ \t]*)|(?:(?:[-+*]|[0-9]+[.)])[ \t]+))*'
    + _EMPHASIS + r'?(' + _TERMS + r')'
    + r'(?:[ \t]*:[ \t]*' + _EMPHASIS + r'?|'
    + _EMPHASIS + r'?(?:[ \t]*:|[ \t]+means\b))',
    re.IGNORECASE | re.MULTILINE)


def _text(value):
    if not isinstance(value, str):
        raise ValueError('Notes must be UTF-8 text.')
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise ValueError('Notes must be UTF-8 text.') from None
    if '\x00' in value or '\r' in value.replace('\r\n', ''):
        raise ValueError('Invalid notes text.')
    return value


def _form(sentence):
    if _A1.fullmatch(sentence) or _A2.fullmatch(sentence):
        return 'description'
    if _S1.fullmatch(sentence) or _S2.fullmatch(sentence):
        return 'style'
    return None


def _parse_notes(text):
    _text(text)
    matches = list(_HEADING.finditer(text))
    if not matches:
        return text, (), False
    if len(matches) != 1:
        raise ValueError('Notes need one trailing section.')
    heading = matches[0]
    body = text[:heading.start()]
    if body and not body.replace('\r\n', '\n').endswith('\n\n'):
        raise ValueError('Notes must follow a blank line.')
    tail = text[heading.end():]
    lines = tail.split('\n') if tail else []
    if lines and lines[-1] == '':
        lines.pop()
    items = []
    for line in lines:
        if line.endswith('\r'):
            line = line[:-1]
        if not line.startswith('- ') or _form(line[2:]) is None:
            raise ValueError('Notes need plain top-level items in the closed grammar.')
        items.append(line[2:])
    if len(items) != len(set(items)):
        raise ValueError('Duplicate notes are refused.')
    return body, tuple(items), True


def split_notes(text):
    """Return exact body prefix and immutable sentences; malformed notes raise.

    No section returns ``(text, ())``. Empty sections are valid. The exact raw
    section, when present, is ``text[len(body):]``. Callers must verify provenance
    before stripping it; an unowned lookalike stays ordinary approved body text.
    """
    body, items, _ = _parse_notes(text)
    return body, items


def _definitions(vocabulary):
    # Scan the supplied active text, including unowned lookalike sections.
    # Real grammar-constrained own notes cannot contain these definitions.
    return {match.group(1).lower() for pattern in (_QUOTED_TERM, _BOLD_TERM, _DEFINED_TERM)
            for match in pattern.finditer(vocabulary)}


def _card_body(text):
    header, separator, body = text.replace('\r\n', '\n').partition('\n\n')
    lines = header.split('\n')
    return bool(separator and body.strip() and len(lines) == 3 and
                all(line.startswith(prefix) and line[len(prefix):]
                    for prefix, line in zip(('Name: ', 'Use when: ', 'Tools: '), lines)))


def _creation_prefix(old, body):
    if not body.startswith(old):
        return False
    suffix = body[len(old):].replace('\r\n', '\n')
    normalized = old.replace('\r\n', '\n')
    trailing = len(normalized) - len(normalized.rstrip('\n'))
    return suffix == '\n' * max(0, 2 - trailing)


def check(file, old, new, *, owned=False, vocabulary=''):
    """Classify a direct notes-only edit; every unknown case returns False.

    ``owned`` is a caller-verified generation/provenance fact, never a byte-match
    heuristic. Both callers separately prove that a card belongs to the active
    roster and run the ordinary candidate/card validation. ``vocabulary`` is the
    active vocabulary text; this function never guesses ownership to hide it.
    """
    if not isinstance(file, str) or type(owned) is not bool:
        return False
    card = _CARD.fullmatch(file)
    if file not in _CORE and (card is None or card.group(1) in _RESERVED):
        return False
    try:
        _text(vocabulary)
        old_body, old_items, old_section = _parse_notes(old)
        new_body, new_items, new_section = _parse_notes(new)
    except ValueError:
        return False
    if old_section:
        if not owned or old_body != new_body:
            return False
    elif not new_section or not _creation_prefix(old, new_body):
        return False
    if card is not None and not _card_body(old_body):
        return False
    changed = set(old_items) ^ set(new_items)
    definitions = _definitions(vocabulary)
    for sentence in changed:
        form = _form(sentence)
        if form == 'description':
            continue
        if form != 'style' or file != 'VOCABULARY.md':
            return False
        words = set(sentence[:-1].split())
        if definitions & words:
            return False
    return True
