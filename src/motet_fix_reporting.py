"""In-memory owner reports, admitted only by the checked-answer boundary.

Package 2 supplies a private Store, a version and a private-name reader bound to
its chosen code folder. Importing this module never opens owner state.
"""
import re
import unicodedata
from dataclasses import dataclass

from deck_log import SECRET, LOCAL_CAPABILITY

EMAIL = re.compile(r'(?i)(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}(?![\w.-])')
HOME_PATH = re.compile(r'(?i)(?:/(?:Users|home)/[^\s]+|[a-z]:[\\/]Users[\\/][^\s]+|~[/\\][^\s]+)')
# Same word grammar and Unicode folding as the publication privacy scanner.
NAME_WORD = re.compile(r'\b\w+\b')
I_VARIANTS = str.maketrans({'\u0130': 'i', '\u0131': 'i'})

def _private_fold(value):
    return unicodedata.normalize('NFC', value).translate(I_VARIANTS).casefold()


REFUSAL = 'Use made-up examples without home paths, email addresses, keys, local links or private names; nothing was staged.'
UNAVAILABLE = 'Bug reports are unavailable without a code folder.'
REPORT_BUG_TOOL = {
    'name': 'report_bug',
    'description': 'Report a problem the owner described. Use made-up examples, not private details. This stages a report only: it is saved after the answer passes its checks. It never starts a fix or sends a message.',
    'input_schema': {'type': 'object', 'additionalProperties': False,
        'properties': {key: {'type': 'string', 'minLength': 1, 'maxLength': 2000}
                       for key in ('what', 'steps', 'area')},
        'required': ['what', 'steps', 'area']},
}


class ReportError(ValueError):
    pass


@dataclass
class Stage:
    service: object
    request_id: str
    code_folder: object
    fields: object = None

    @property
    def items(self):
        return (dict(self.fields),) if self.fields is not None else ()

    def stage(self, **fields):
        self.service.validate(fields, self.code_folder)
        if self.fields is not None and self.fields != fields:
            raise ReportError('This answer already staged a different bug report.')
        self.fields = dict(fields)
        return {'staged': True, 'note': 'Not saved until this answer passes publication checks.'}


class Service:
    def __init__(self, store, *, version, private_names, path_pattern):
        # private_names(folder) must read the chosen checkout's own list, failing
        # closed on unreadable/unsafe input. No release-checkout fallback exists.
        self.store, self.version = store, version
        self.private_names, self.path_pattern = private_names, path_pattern

    def folder(self):
        value = self.store.code_folder
        return value() if callable(value) else value

    def capture(self, request_id):
        folder = self.folder()
        if not folder:
            return None
        return Stage(self, request_id, folder)

    def validate(self, fields, folder):
        if not folder or self.folder() != folder:
            raise ReportError(UNAVAILABLE)
        if (set(fields) != {'what', 'steps', 'area'} or
                any(not isinstance(v, str) or not v.strip() or len(v) > 2000
                    or any(ord(c) < 32 and c not in '\n\t' for c in v) for v in fields.values())):
            raise ReportError('A bug report needs what happened, steps and an area, in plain text.')
        try:
            names = self.private_names(folder)
            if not isinstance(names, (tuple, list, set, frozenset)) or any(not isinstance(n, str) or not n for n in names):
                raise ValueError()
        except Exception:
            raise ReportError('The code folder privacy list could not be checked; nothing was staged.') from None
        private_names = {_private_fold(name) for name in names}
        for value in fields.values():
            value = unicodedata.normalize('NFC', value)
            if (SECRET.search(value) or LOCAL_CAPABILITY.search(value) or EMAIL.search(value)
                    or HOME_PATH.search(value) or self.path_pattern.search(value)
                    or any(_private_fold(word.group()) in private_names for word in NAME_WORD.finditer(value))):
                raise ReportError(REFUSAL)

    def publish(self, stage):
        if stage.service is not self or stage.fields is None:
            return None
        # Check the gate and privacy list again at publication, without retaining
        # a report if the owner changed the setting or list during the answer.
        self.validate(stage.fields, stage.code_folder)
        return self.store.admit_owner(stage.request_id, dict(stage.fields), version=self.version)

    def record_fault(self, fault):
        return self.store.record_fault(fault, version=self.version)
