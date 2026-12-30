"""Canonical bridge guards for the dormant split storage layout."""
from duplum import namespace
from duplum.attachment_marker import MARKER, sqlite_marker_available, sqlite_payload_state


class SplitGuardError(ValueError):
    """The connection cannot enforce the split guard declarations."""


def bridge_trigger_definitions(db):
    """Require the exact marker semantics on the connection using these guards."""
    if not sqlite_marker_available(db):
        raise SplitGuardError('schema_marker_unavailable')
    triggers = namespace.trigger_definitions(include_owner_admissions=True)
    triggers.update(namespace.NEW_BINDING_TRIGGERS)
    for event in ('INSERT', 'UPDATE'):
        name = f'{namespace.TRIGGER_PREFIX}requests_id_{event.lower()}'
        condition = (f'EXISTS (SELECT 1 FROM foreign_ids WHERE id=NEW.id) '
                     f'OR {sqlite_payload_state("NEW.data")} = {MARKER} '
                     "OR CASE WHEN typeof(NEW.data)='text' "
                     "AND instr(CAST(NEW.data AS BLOB), x'00')=0 AND json_valid(NEW.data) "
                     "THEN json_type(NEW.data)<>'object' ELSE 1 END")
        triggers[name] = (f'CREATE TRIGGER {name} BEFORE {event} ON requests WHEN {condition} '
                          f"BEGIN SELECT RAISE(ROLLBACK, '{namespace.CONFLICT}'); END")
    return triggers
