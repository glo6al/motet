"""Owner policy admission inside the host's already-open reservation.

The trusted host authenticates this call path and supplies its storage writer.
Owner requests stay in their own ledger, outside agent-visible requests.
"""


from duplum.owner_records import OwnerOperations


class OwnerAdmissionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def check_slots(history, pending, recent, *, max_pending, max_records):
    if pending >= max_pending:
        raise OwnerAdmissionError(429, 'Too many unresolved message deliveries are being tracked. Older messages may still run; no new message was sent.')
    if history >= max_records:
        raise OwnerAdmissionError(429, 'Message history is at its storage limit. No new message was sent.')
    if recent >= 10:
        raise OwnerAdmissionError(429, 'Too many messages were submitted in the last minute. No new message was sent.')


def admit(db, row, counts, *, check_slots, write, before_write=(), guarded=False):
    """Check the owner class and admission order; the host owns commit and rollback."""
    if row.get('origin') == 'peer':
        raise OwnerAdmissionError(400, 'Only owner requests use owner admission.')
    if guarded and OwnerOperations(db).request_exists(row['request_id']).fetchone():
        raise OwnerAdmissionError(409, 'That identifier is reserved for a different operation.')
    check_slots(*counts)
    for hook in before_write:
        hook()
    write(row)
    return row
