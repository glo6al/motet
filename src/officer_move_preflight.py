"""Dormant host facts for the future records move; reads only, never startup.

Delivery authority belongs to the bridge. This reader supplies only retained
host memberships, unfinished owner bookkeeping, and attachment safeguards.
It does not drain host-only attachment work or expose saved message content.
The caller owns the inspection window and the shared read snapshot.
"""
import json
import sqlite3
from contextlib import contextmanager

import _duplum_path
from duplum.move_preflight import HostFacts, PreflightDamaged, PreflightUnavailable
from duplum import move_preflight, owner_protocol
from duplum.protection import HostProtectionOperation


@contextmanager
def inspection_window(store, stopped_producers):
    """Issue dormant inspection evidence from the actual store's own objects."""
    from officer_messaging import MessagingStore
    pair = MessagingStore._inspection_pair(store)
    if pair is None:
        raise PreflightUnavailable('The store could not be established.')
    db, lock = pair
    # Call the real implementation directly; a stand-in cannot override it.
    def current_pair():
        return MessagingStore._inspection_pair(store) or (None, None)
    with move_preflight._registered_store(db, lock, current_pair):
        with move_preflight.inspection_window(db, lock, stopped_producers) as evidence:
            yield evidence


class MoveHostProtection(HostProtectionOperation):
    """Project protected rows only from the move's exact H snapshot."""

    def __init__(self, db):
        from attachments_owner_guards import (
            OwnerAttachmentGuard, bind_uninstalled_payload_state, sqlite_payload_state,
        )
        if not db.in_transaction:
            raise PreflightUnavailable('The host snapshot is unavailable.')
        guard = OwnerAttachmentGuard.probe(db)
        if guard is not None:
            guard.require_unshadowed()
            selected = sqlite_payload_state
        else:
            selected = bind_uninstalled_payload_state(db)
        self._db = db
        self._expression = selected('requests.data')

    def classified_rows(self, db):
        if db is not self._db or not db.in_transaction:
            raise PreflightUnavailable('The host snapshot is unavailable.')
        expression = self._expression
        return db.execute('SELECT id,CASE WHEN (' + expression + ')=0 THEN data END,(' +
                          expression + ') FROM main.requests')


def move_payload_rows(db):
    """Bind the host's protection policy to a fresh coordinator connection."""
    return MoveHostProtection(db)


_HOST_REQUEST_KINDS = frozenset(('attachment', 'legacy', 'unsent'))
_MIRROR_TABLES = frozenset(('owner_copies', 'owner_mirror_cursor', 'owner_mirror_reports'))
_GUARD_TABLES = frozenset(('owner_attachment_links', 'owner_attachment_outcomes',
                           'owner_attachment_payload_permit'))


def _object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise PreflightDamaged('Host records could not be read.') from None
    if type(value) is not dict:
        raise PreflightDamaged('Host records could not be read.')
    return value


def _readable_intent(ident, digest, raw, text_encoding):
    try:
        if text_encoding is not None:
            raw = raw.decode(text_encoding)
        identity = owner_protocol.Identity.load(json.loads(raw))
        return (identity.id, identity.digest) == (ident, digest)
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return False


def read_host_facts(db, request_kinds):
    """Read H facts in the caller's existing window, without a transaction write.

The bridge classifies shared request rows; the host lists the memberships it
keeps. An ask or fulfilment may share a delivery ID as provenance. These
memberships are separate from attachment ownership and authorize no resend.
Any incomplete group or unreadable fact refuses the move with no content.
"""
    try:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for group in (_MIRROR_TABLES, _GUARD_TABLES):
            if names & group and not group <= names:
                raise PreflightDamaged('Host records could not be read.')
        if 'owner_intents' in names and not _MIRROR_TABLES <= names:
            raise PreflightDamaged('Host records could not be read.')

        memberships = {}
        record_reasons = {}

        def add(ident, source):
            if not isinstance(ident, str) or not ident:
                raise PreflightDamaged('Host records could not be read.')
            memberships.setdefault(ident, set()).add(source)

        def note(ident, reason):
            record_reasons.setdefault(ident, []).append(reason)

        for ident, kind in request_kinds:
            if kind in _HOST_REQUEST_KINDS:
                add(ident, kind)
        for table, column in (('controls', 'id'), ('expired_controls', 'id'), ('asks', 'id'),
                              ('request_fulfillments', 'request_id'),
                              ('request_fulfillments', 'control_request_id')):
            for ident, in db.execute('SELECT ' + column + ' FROM ' + table):
                add(ident, table + '.' + column)

        pending_intents = unreadable_intents = 0
        refused_intents = set()
        if 'owner_intents' in names:
            # Let the identity parser classify malformed text without ending the scan.
            encoding, = db.execute('PRAGMA encoding').fetchone()
            for ident, source, phase, digest, raw, identity_type in db.execute(
                    'SELECT id,source_id,phase,hash,CAST(identity AS BLOB),typeof(identity) FROM owner_intents'):
                add(ident, 'owner_intents.id')
                if source is not None:
                    add(source, 'owner_intents.source_id')
                if phase == 'pending':
                    text_encoding = encoding if identity_type == 'text' else None
                    if _readable_intent(ident, digest, raw, text_encoding):
                        pending_intents += 1
                        note(ident, 'owner_intent_pending')
                    else:
                        unreadable_intents += 1
                        note(ident, 'intent_unreadable')
                elif phase == 'refused':
                    refused_intents.add(ident)

        admitting_copies = 0
        if 'owner_copies' in names:
            for ident, raw in db.execute('SELECT id,data FROM owner_copies'):
                add(ident, 'owner_copies.id')
                if _object(raw).get('state') == 'admitting':
                    admitting_copies += 1
                    note(ident, 'owner_copy_admitting')

        retry_reservations = stranded_retries = 0
        for ident, raw in db.execute('SELECT id,decision FROM asks WHERE decision IS NOT NULL'):
            unsent = _object(raw).get('unsent')
            if isinstance(unsent, dict) and unsent.get('state') == 'retrying':
                retry_id = unsent.get('retrying_by')
                if type(retry_id) is str and retry_id in refused_intents:
                    stranded_retries += 1
                    note(ident, 'retry_stranded')
                else:
                    retry_reservations += 1
                    note(ident, 'retry_reserved')

        protected = set()
        if _GUARD_TABLES <= names:
            for table in ('owner_attachment_links', 'owner_attachment_outcomes'):
                for ident, in db.execute('SELECT owner_request_id FROM ' + table):
                    if not isinstance(ident, str) or not ident:
                        raise PreflightDamaged('Host records could not be read.')
                    protected.add(ident)
        return HostFacts({ident: frozenset(sources) for ident, sources in memberships.items()},
                         pending_intents, admitting_copies, retry_reservations, frozenset(protected),
                         unreadable_intents, stranded_retries,
                         {ident: tuple(reasons) for ident, reasons in record_reasons.items()})
    except PreflightDamaged:
        raise
    except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise PreflightUnavailable('Host records could not be read.') from None
