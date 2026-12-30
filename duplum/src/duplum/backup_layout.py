"""Fixed host-free cohort paths and the managed-run inventory limit."""
import re

ATTACHMENT_DIRECTORY = 'attachments'
LEDGER = 'ledger.sqlite3'
WRITER_LOCK = 'writer.lock'
OBJECTS = 'objects'
ATTACHMENT_DATABASE = LEDGER_PATH = 'attachments/ledger.sqlite3'
ATTACHMENT_LOCK = WRITER_LOCK_PATH = 'attachments/writer.lock'
ATTACHMENT_OBJECTS = OBJECTS_PATH = 'attachments/objects'
MANAGED = 'managed-claude'
MANAGED_LOCK = 'managed-claude.lock'
REGISTRY = 'registry.sqlite3'
REGISTRY_LOCK = 'registry.lock'
REGISTRY_EXPECTED = 'registry.expected'
MANAGED_EXPECTED = 'managed-claude.expected'
ANCHOR = 'native-attachment-namespace.expected'
AUTHORITY = 'native-attachment-namespace.authority'
READINESS = 'managed-claude-readiness.json'
NEW_CHAT = 'new-chat'
NEW_CHAT_DATABASE = 'journal.sqlite'
NEW_CHAT_LOCK = 'writer.lock'
RUN_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z')
RUN_FILES = frozenset(('manifest.json', 'token', 'run.lock', 'not-started',
                       'ledger.sqlite3', 'ledger.sqlite3-journal', 'control.json'))
MAX_MANAGED_INVENTORY = 4096 * 8 + 4


def managed_file(name):
    parts = name.split('/')
    return (len(parts) == 2 and parts[0] == MANAGED and parts[1] in
            (REGISTRY, REGISTRY_LOCK, REGISTRY_EXPECTED, REGISTRY + '-journal') or
            len(parts) == 3 and parts[0] == MANAGED and
            RUN_ID.fullmatch(parts[1]) is not None and parts[2] in RUN_FILES)


def managed_directory(name):
    parts = name.split('/')
    return name == MANAGED or (len(parts) == 2 and parts[0] == MANAGED and
                               RUN_ID.fullmatch(parts[1]) is not None)
